from __future__ import annotations

import logging
import re
import shutil
from typing import TYPE_CHECKING, Annotated, Any

import andi
import attr
import parsel
import pytest
from andi.typeutils import strip_annotated
from scrapy import Request
from scrapy.http import Response  # noqa: TC002
from scrapy.utils.defer import deferred_f_from_coro_f
from url_matcher import Patterns
from url_matcher.util import get_domain
from web_poet import Injectable, ItemPage, RulesRegistry, field
from web_poet.annotated import AnnotatedInstance
from web_poet.mixins import ResponseShortcutsMixin
from web_poet.rules import ApplyRule

from scrapy_poet import (
    DummyResponse,
    DynamicDeps,
    HttpResponseProvider,
    PageObjectInputProvider,
)
from scrapy_poet.injection import (
    Injector,
    check_all_providers_are_callable,
    get_injector_for_testing,
    get_response_for_testing,
    is_class_provided_by_any_provider_fn,
)
from scrapy_poet.injection_errors import (
    InjectionError,
    MalformedProvidedClassesError,
    NonCallableProviderError,
    UndeclaredProvidedTypeError,
)

from .test_providers import Name, Price

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path


def get_provider(
    classes: Any, content: str | None = None
) -> type[PageObjectInputProvider]:
    class Provider(PageObjectInputProvider):
        provided_classes = classes
        require_response = False

        def __init__(self, crawler: Any) -> None:
            self.crawler = crawler

        def is_provided(self, type_: Any) -> bool:
            return super().is_provided(strip_annotated(type_))

        def __call__(self, to_provide: set[Any]) -> list[Any]:
            result = []
            for cls in to_provide:
                obj = cls(content) if content else cls()
                if metadata := getattr(cls, "__metadata__", None):
                    obj = AnnotatedInstance(obj, metadata)
                result.append(obj)
            return result

    return Provider


def get_provider_requiring_response(
    classes: set[Any],
) -> type[PageObjectInputProvider]:
    class Provider(PageObjectInputProvider):
        provided_classes = classes
        require_response = True

        def __init__(self, crawler: Any) -> None:
            self.crawler = crawler

        def __call__(self, to_provide: set[Any], response: Response) -> list[Any]:
            return [cls() for cls in classes]

    return Provider


class ClsReqResponse(str):
    pass


class Cls1(str):
    pass


class Cls2(str):
    pass


class ClsNoProvided(str):
    pass


class ClsNoProviderRequired(Injectable, str):
    pass


class ExpensiveDependency1:
    pass


class ExpensiveDependency2:
    pass


@attr.define
class MyItem(Injectable):
    exp: ExpensiveDependency2
    i: int


@attr.define
class MyPage(ItemPage[MyItem]):
    expensive: ExpensiveDependency2

    @field
    def i(self) -> int:
        return 42

    @field
    def exp(self) -> ExpensiveDependency2:
        return self.expensive


def get_providers_for_testing() -> dict[type[PageObjectInputProvider], int]:
    prov1 = get_provider_requiring_response({ClsReqResponse})
    prov2 = get_provider({Cls1, Cls2})
    # Duplicating them because they should work even in this situation
    return {prov1: 1, prov2: 2, prov1: 3, prov2: 4}  # noqa: F602


@pytest.fixture
def providers() -> dict[type[PageObjectInputProvider], int]:
    return get_providers_for_testing()


@pytest.fixture
def injector(providers: dict[type[PageObjectInputProvider], int]) -> Injector:
    return get_injector_for_testing(providers)


@attr.s(auto_attribs=True, frozen=True, eq=True, order=True)
class WrapCls(Injectable):
    a: ClsReqResponse


class TestInjector:
    def test_constructor(self) -> None:
        injector = get_injector_for_testing(get_providers_for_testing())
        assert injector.is_class_provided_by_any_provider(ClsReqResponse)
        assert injector.is_class_provided_by_any_provider(Cls1)
        assert not injector.is_class_provided_by_any_provider(ClsNoProvided)

        for provider in injector.providers:
            assert (
                injector.is_provider_requiring_scrapy_response[provider]
                == provider.require_response
            )

    def test_non_callable_provider_error(self) -> None:
        """Checks that a exception is raised when a provider is not callable"""

        class NonCallableProvider(PageObjectInputProvider):
            pass

        with pytest.raises(NonCallableProviderError):
            get_injector_for_testing({NonCallableProvider: 1})

    def test_discover_callback_providers(
        self,
        injector: Injector,
        providers: dict[type[PageObjectInputProvider], int],
        request: pytest.FixtureRequest,
    ) -> None:
        def discover_fn(callback: Callable[..., Any]) -> set[PageObjectInputProvider]:
            request = Request("http://example.com", callback=callback)
            return injector.discover_callback_providers(request)

        providers_list = list(providers.keys())

        def callback_0(a: ClsNoProvided) -> None:
            pass

        assert set(map(type, discover_fn(callback_0))) == set()

        def callback_1(a: ClsReqResponse, b: Cls2) -> None:
            pass

        assert set(map(type, discover_fn(callback_1))) == set(providers_list)

        def callback_2(a: Cls1, b: Cls2) -> None:
            pass

        assert set(map(type, discover_fn(callback_2))) == {providers_list[1]}

        def callback_3(a: ClsNoProvided, b: WrapCls) -> None:
            pass

        assert set(map(type, discover_fn(callback_3))) == {providers_list[0]}

    def test_is_scrapy_response_required(self, injector: Injector) -> None:
        def callback_no_1(response: DummyResponse, a: Cls1) -> None:
            pass

        response = get_response_for_testing(callback_no_1)
        assert response.request
        assert not injector.is_scrapy_response_required(response.request)

        def callback_yes_1(response, a: Cls1) -> None:  # type: ignore[no-untyped-def]
            pass

        response = get_response_for_testing(callback_yes_1)
        assert response.request
        assert injector.is_scrapy_response_required(response.request)

        def callback_yes_2(response: DummyResponse, a: ClsReqResponse) -> None:
            pass

        response = get_response_for_testing(callback_yes_2)
        assert response.request
        assert injector.is_scrapy_response_required(response.request)

    def test_build_plan_cache(self, injector: Injector) -> None:
        def callback(a: Cls1) -> None:
            pass

        response = get_response_for_testing(callback)
        assert response.request
        request = response.request
        plan1 = injector.build_plan(request)
        plan2 = injector.build_plan(request)
        assert plan1 is plan2

    def test_build_plan_cache_inject_change(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        def callback(dd: DynamicDeps) -> None:
            pass

        provider = get_provider({Cls1, Cls2})
        injector = get_injector_for_testing({provider: 1})

        with caplog.at_level(logging.WARNING, logger="scrapy_poet.injection"):
            response = get_response_for_testing(callback, meta={"inject": [Cls1]})
            assert response.request
            request = response.request
            plan1 = injector.build_plan(request)

            # Change inject — should rebuild and log one warning.
            request.meta["inject"] = [Cls2]
            plan2 = injector.build_plan(request)
            assert plan2 is not plan1
            assert len(caplog.records) == 1
            assert "inject" in caplog.records[0].message

            # Same inject — cache hit, no new warning.
            plan3 = injector.build_plan(request)
            assert plan3 is plan2
            assert len(caplog.records) == 1

            # inject changes on a different request — rebuilds, no new warning.
            response2 = get_response_for_testing(callback, meta={"inject": [Cls1]})
            assert response2.request
            injector.build_plan(response2.request)
            response2.request.meta["inject"] = [Cls2]
            injector.build_plan(response2.request)
            assert len(caplog.records) == 1

    @deferred_f_from_coro_f
    async def test_build_instances_methods(self, injector: Injector) -> None:
        def callback(
            response: DummyResponse,
            a: Cls1,
            b: Cls2,
            c: WrapCls,
            d: ClsNoProviderRequired,
        ) -> None:
            pass

        response = get_response_for_testing(callback)
        assert response.request
        request = response.request
        plan = injector.build_plan(response.request)
        instances = await injector.build_instances(request, response, plan)
        assert instances == {
            Cls1: Cls1(),
            Cls2: Cls2(),
            WrapCls: WrapCls(ClsReqResponse()),
            ClsReqResponse: ClsReqResponse(),
            ClsNoProviderRequired: ClsNoProviderRequired(),
        }
        assert injector.weak_cache[request].keys() == {ClsReqResponse, Cls1, Cls2}

        instances = await injector.build_instances_from_providers(
            request, response, plan
        )
        assert instances == {
            Cls1: Cls1(),
            Cls2: Cls2(),
            ClsReqResponse: ClsReqResponse(),
        }
        assert injector.weak_cache[request].keys() == {ClsReqResponse, Cls1, Cls2}

    @deferred_f_from_coro_f
    async def test_build_instances_from_providers_unexpected_return(self) -> None:
        class WrongProvider(get_provider({Cls1})):  # type: ignore[misc]
            def __call__(self, to_provide: set[Any]) -> list[Any]:
                return [*super().__call__(to_provide), Cls2()]

        injector = get_injector_for_testing({WrongProvider: 0})

        def callback(response: DummyResponse, a: Cls1) -> None:
            pass

        response = get_response_for_testing(callback)
        assert response.request
        plan = injector.build_plan(response.request)
        with pytest.raises(UndeclaredProvidedTypeError) as exinf:
            await injector.build_instances_from_providers(
                response.request, response, plan
            )
        assert injector.weak_cache.get(response.request) is None

        assert "Provider" in str(exinf.value)
        assert "Cls2" in str(exinf.value)
        assert "Cls1" in str(exinf.value)

    @pytest.mark.parametrize(
        "str_list",
        [
            ["1", "2", "3"],
            ["3", "2", "1"],
            ["1", "3", "2"],
        ],
    )
    @deferred_f_from_coro_f
    async def test_build_instances_from_providers_respect_priorities(
        self, str_list: list[str]
    ) -> None:
        providers = {get_provider({str}, text): int(text) for text in str_list}
        injector = get_injector_for_testing(providers)

        def callback(response: DummyResponse, arg: str) -> None:
            pass

        response = get_response_for_testing(callback)
        assert response.request
        plan = injector.build_plan(response.request)
        instances = await injector.build_instances_from_providers(
            response.request, response, plan
        )
        assert injector.weak_cache[response.request].keys() == {str}

        assert instances[str] == min(str_list)

    @deferred_f_from_coro_f
    async def test_build_callback_dependencies(self, injector: Injector) -> None:
        def callback(
            response: DummyResponse,
            a: Cls1,
            b: Cls2,
            c: WrapCls,
            d: ClsNoProviderRequired,
        ) -> None:
            pass

        response = get_response_for_testing(callback)
        assert response.request
        kwargs = await injector.build_callback_dependencies(response.request, response)
        kwargs_types = {key: type(value) for key, value in kwargs.items()}
        assert kwargs_types == {
            "a": Cls1,
            "b": Cls2,
            "c": WrapCls,
            "d": ClsNoProviderRequired,
        }

    @staticmethod
    async def _assert_instances(
        injector: Injector,
        callback: Callable[..., Any],
        expected_instances: dict[Any, Any],
        expected_kwargs: dict[str, Any],
        reqmeta: dict[str, Any] | None = None,
    ) -> None:
        response = get_response_for_testing(callback, meta=reqmeta)
        assert response.request
        request = response.request

        plan = injector.build_plan(response.request)
        instances = await injector.build_instances(request, response, plan)
        assert instances == expected_instances

        kwargs = await injector.build_callback_dependencies(request, response)
        assert kwargs == expected_kwargs

    def test_annotated_provide(self, injector: Injector) -> None:
        assert injector.is_class_provided_by_any_provider(Annotated[Cls1, 42])

    @deferred_f_from_coro_f
    async def test_annotated_build(self, injector: Injector) -> None:
        def callback(
            a: Cls1,
            b: Annotated[Cls2, 42],
        ) -> None:
            pass

        expected_instances = {
            Cls1: Cls1(),
            Annotated[Cls2, 42]: Cls2(),
        }
        expected_kwargs = {
            "a": Cls1(),
            "b": Cls2(),
        }
        await self._assert_instances(
            injector, callback, expected_instances, expected_kwargs
        )

    @deferred_f_from_coro_f
    async def test_annotated_build_only(self, injector: Injector) -> None:
        def callback(
            a: Annotated[Cls1, 42],
        ) -> None:
            pass

        expected_instances = {
            Annotated[Cls1, 42]: Cls1(),
        }
        expected_kwargs = {
            "a": Cls1(),
        }
        await self._assert_instances(
            injector, callback, expected_instances, expected_kwargs
        )

    @deferred_f_from_coro_f
    async def test_annotated_build_duplicate(self, injector: Injector) -> None:
        def callback(
            a: Cls1,
            b: Cls2,
            c: Annotated[Cls2, 42],
            d: Annotated[Cls2, 43],
        ) -> None:
            pass

        expected_instances = {
            Cls1: Cls1(),
            Cls2: Cls2(),
            Annotated[Cls2, 42]: Cls2(),
            Annotated[Cls2, 43]: Cls2(),
        }
        expected_kwargs = {
            "a": Cls1(),
            "b": Cls2(),
            "c": Cls2(),
            "d": Cls2(),
        }
        await self._assert_instances(
            injector, callback, expected_instances, expected_kwargs
        )

    @deferred_f_from_coro_f
    async def test_annotated_build_no_support(self, injector: Injector) -> None:
        # get_provider_requiring_response() returns a provider that doesn't support Annotated
        def callback(
            a: Cls1,
            b: Annotated[ClsReqResponse, 42],
        ) -> None:
            pass

        response = get_response_for_testing(callback)
        assert response.request
        request = response.request

        plan = injector.build_plan(response.request)
        instances = await injector.build_instances_from_providers(
            request, response, plan
        )
        assert instances == {
            Cls1: Cls1(),
        }

    @deferred_f_from_coro_f
    async def test_annotated_build_duplicate_forbidden(
        self,
    ) -> None:
        class Provider(PageObjectInputProvider):
            provided_classes = {Cls1}
            require_response = False

            def __init__(self, crawler: Any) -> None:
                self.crawler = crawler

            def is_provided(self, type_: Callable[..., Any]) -> bool:
                return super().is_provided(strip_annotated(type_))

            def __call__(self, to_provide: set[Any]) -> list[Any]:
                result = []
                processed_classes = set()
                for cls in to_provide:
                    if (cls_stripped := strip_annotated(cls)) in processed_classes:
                        raise ValueError(
                            f"Different instances of {cls_stripped.__name__} requested"
                        )
                    processed_classes.add(cls_stripped)
                    obj = cls()
                    if metadata := getattr(cls, "__metadata__", None):
                        obj = AnnotatedInstance(obj, metadata)
                    result.append(obj)
                return result

        def callback(
            a: Annotated[Cls1, 42],
            b: Annotated[Cls1, 43],
        ) -> None:
            pass

        response = get_response_for_testing(callback)
        assert response.request
        request = response.request

        providers = {
            Provider: 1,
        }
        injector = get_injector_for_testing(providers)

        plan = injector.build_plan(response.request)
        with pytest.raises(ValueError, match="Different instances of Cls1 requested"):
            await injector.build_instances(request, response, plan)

    @deferred_f_from_coro_f
    async def test_build_callback_dependencies_minimize_provider_calls(self) -> None:
        """Test that build_callback_dependencies does not call any given
        provider more times than it needs when one provided class is requested
        directly while another is a page object dependency requested through
        an item."""

        class ExpensiveProvider(PageObjectInputProvider):
            provided_classes = {ExpensiveDependency1, ExpensiveDependency2}

            def __init__(self, injector: Injector) -> None:
                super().__init__(injector)
                self.call_count = 0

            def __call__(self, to_provide: set[Any]) -> list[Any]:
                self.call_count += 1
                if self.call_count > 1:
                    raise RuntimeError(
                        "The expensive dependency provider has been called "
                        "more than once."
                    )
                return [cls() for cls in to_provide]

        def callback(
            expensive: ExpensiveDependency1,
            item: MyItem,
        ) -> None:
            pass

        providers = {
            ExpensiveProvider: 2,
        }
        injector = get_injector_for_testing(providers)
        injector.registry.add_rule(ApplyRule("", use=MyPage, to_return=MyItem))
        response = get_response_for_testing(callback)
        assert response.request

        # This would raise RuntimeError if expectations are not met.
        kwargs = await injector.build_callback_dependencies(response.request, response)

        # Make sure the test does not simply pass because some dependencies were
        # not injected at all.
        assert set(kwargs.keys()) == {"expensive", "item"}

    @deferred_f_from_coro_f
    async def test_dynamic_deps(self) -> None:
        def callback(dd: DynamicDeps) -> None:
            pass

        provider = get_provider({Cls1, Cls2})
        injector = get_injector_for_testing({provider: 1})

        expected_instances = {
            DynamicDeps: DynamicDeps({Cls1: Cls1(), Cls2: Cls2()}),
            Cls1: Cls1(),
            Cls2: Cls2(),
        }
        expected_kwargs = {
            "dd": DynamicDeps({Cls1: Cls1(), Cls2: Cls2()}),
        }
        await self._assert_instances(
            injector,
            callback,
            expected_instances,
            expected_kwargs,
            reqmeta={"inject": [Cls1, Cls2]},
        )

    @deferred_f_from_coro_f
    async def test_dynamic_deps_mix(self) -> None:
        def callback(c1: Cls1, dd: DynamicDeps) -> None:
            pass

        provider = get_provider({Cls1, Cls2})
        injector = get_injector_for_testing({provider: 1})

        response = get_response_for_testing(callback, meta={"inject": [Cls1, Cls2]})
        assert response.request
        request = response.request

        plan = injector.build_plan(response.request)
        instances = await injector.build_instances(request, response, plan)
        assert instances == {
            DynamicDeps: DynamicDeps({Cls1: Cls1(), Cls2: Cls2()}),
            Cls1: Cls1(),
            Cls2: Cls2(),
        }
        assert instances[Cls1] is instances[DynamicDeps][Cls1]
        assert instances[Cls2] is instances[DynamicDeps][Cls2]

        kwargs = await injector.build_callback_dependencies(request, response)
        assert kwargs == {
            "c1": Cls1(),
            "dd": DynamicDeps({Cls1: Cls1(), Cls2: Cls2()}),
        }
        assert kwargs["c1"] is kwargs["dd"][Cls1]

    @deferred_f_from_coro_f
    async def test_dynamic_deps_same_name(self) -> None:
        def callback(dd: DynamicDeps) -> None:
            pass

        cls_a = type("SameName", (), {})
        cls_b = type("SameName", (), {})
        provider = get_provider({cls_a, cls_b})
        injector = get_injector_for_testing({provider: 1})

        response = get_response_for_testing(callback, meta={"inject": [cls_a, cls_b]})
        assert response.request
        kwargs = await injector.build_callback_dependencies(response.request, response)
        dd_types = {key: type(value) for key, value in kwargs["dd"].items()}
        assert dd_types == {cls_a: cls_a, cls_b: cls_b}

    @deferred_f_from_coro_f
    async def test_dynamic_deps_no_meta(self) -> None:
        def callback(dd: DynamicDeps) -> None:
            pass

        provider = get_provider({Cls1, Cls2})
        injector = get_injector_for_testing({provider: 1})

        expected_instances = {
            DynamicDeps: DynamicDeps(),
        }
        expected_kwargs = {
            "dd": DynamicDeps(),
        }
        await self._assert_instances(
            injector,
            callback,
            expected_instances,
            expected_kwargs,
        )

    @deferred_f_from_coro_f
    async def test_dynamic_deps_page(self) -> None:
        def callback(dd: DynamicDeps) -> None:
            pass

        injector = get_injector_for_testing({})

        response = get_response_for_testing(callback, meta={"inject": [PricePO]})
        assert response.request
        request = response.request

        plan = injector.build_plan(response.request)
        kwargs = await injector.build_callback_dependencies(request, response)
        kwargs_types = {key: type(value) for key, value in kwargs.items()}
        assert kwargs_types == {
            "dd": DynamicDeps,
        }
        dd_types = {key: type(value) for key, value in kwargs["dd"].items()}
        assert dd_types == {
            PricePO: PricePO,
        }

        instances = await injector.build_instances(request, response, plan)
        assert set(instances) == {Html, PricePO, DynamicDeps}

    @deferred_f_from_coro_f
    async def test_dynamic_deps_item(self) -> None:
        def callback(dd: DynamicDeps) -> None:
            pass

        rules = [ApplyRule(Patterns(include=[]), use=TestItemPage, to_return=TestItem)]
        registry = RulesRegistry(rules=rules)
        injector = get_injector_for_testing({}, registry=registry)

        response = get_response_for_testing(callback, meta={"inject": [TestItem]})
        assert response.request
        request = response.request

        plan = injector.build_plan(response.request)
        kwargs = await injector.build_callback_dependencies(request, response)
        kwargs_types = {key: type(value) for key, value in kwargs.items()}
        assert kwargs_types == {
            "dd": DynamicDeps,
        }
        dd_types = {key: type(value) for key, value in kwargs["dd"].items()}
        assert dd_types == {
            TestItem: TestItem,
        }

        instances = await injector.build_instances(request, response, plan)
        assert set(instances) == {TestItemPage, TestItem, DynamicDeps}

    @deferred_f_from_coro_f
    async def test_dynamic_deps_annotated(self) -> None:
        def callback(dd: DynamicDeps) -> None:
            pass

        provider = get_provider({Cls1, Cls2})
        injector = get_injector_for_testing({provider: 1})

        expected_instances = {
            DynamicDeps: DynamicDeps({Cls1: Cls1(), Cls2: Cls2()}),
            Annotated[Cls1, 42]: Cls1(),
            Annotated[Cls2, "foo"]: Cls2(),
        }
        expected_kwargs = {
            "dd": DynamicDeps({Cls1: Cls1(), Cls2: Cls2()}),
        }
        await self._assert_instances(
            injector,
            callback,
            expected_instances,
            expected_kwargs,
            reqmeta={"inject": [Annotated[Cls1, 42], Annotated[Cls2, "foo"]]},
        )


class Html(Injectable):
    url = "http://example.com"
    text = """<html><body>Price: <span class="price">22</span>€</body></html>"""

    @property
    def selector(self) -> parsel.Selector:
        return parsel.Selector(self.text)


class EurDollarRate(Injectable):
    rate = 1.1


class OtherEurDollarRate(Injectable):
    rate = 2


@attr.s(auto_attribs=True)
class PricePO(ItemPage[Any], ResponseShortcutsMixin):  # type: ignore[type-arg]
    response: Html

    def to_item(self) -> dict[str, Any]:  # type: ignore[override]
        return {"price": float(self.css(".price::text").get("")), "currency": "€"}


@attr.s(auto_attribs=True)
class PriceInDollarsPO(ItemPage[Any]):
    original_po: PricePO
    conversion: EurDollarRate

    def to_item(self) -> dict[str, Any]:  # type: ignore[override]
        item = self.original_po.to_item()
        item["price"] *= self.conversion.rate
        item["currency"] = "$"
        return item


@attr.s(auto_attribs=True)
class TestItem:
    __test__ = False
    foo: int
    bar: str


class TestItemPage(ItemPage[TestItem]):
    async def to_item(self) -> TestItem:
        return TestItem(foo=1, bar="bar")


class TestInjectorStats:
    @pytest.mark.parametrize(
        ("cb_args", "expected"),
        [
            (
                {"price_po": PricePO, "rate_po": EurDollarRate},
                {
                    "tests.test_injection.PricePO",
                    "tests.test_injection.EurDollarRate",
                    "tests.test_injection.Html",
                },
            ),
            (
                {"price_po": PriceInDollarsPO},
                {
                    "tests.test_injection.PricePO",
                    "tests.test_injection.PriceInDollarsPO",
                    "tests.test_injection.Html",
                    "tests.test_injection.EurDollarRate",
                },
            ),
            (
                {},
                set(),
            ),
            (
                {"item": TestItem},
                set(),  # there must be no stats as TestItem is not in the registry
            ),
        ],
    )
    @deferred_f_from_coro_f
    async def test_stats(
        self, cb_args: dict[str, type], expected: set[str], injector: Injector
    ) -> None:
        def callback_factory() -> Callable[..., Any]:
            args = ", ".join([f"{k}: {v.__name__}" for k, v in cb_args.items()])
            ns: dict[str, Any] = {}
            exec(f"def callback(response: DummyResponse, {args}): pass", None, ns)
            callback: Callable[..., Any] = ns["callback"]
            return callback

        callback = callback_factory()
        response = get_response_for_testing(callback)
        assert response.request
        await injector.build_callback_dependencies(response.request, response)
        prefix = "poet/injector/"
        poet_stats = {
            name.replace(prefix, ""): value
            for name, value in injector.crawler.stats.get_stats().items()
            if name.startswith(prefix)
        }
        assert set(poet_stats) == expected
        assert injector.weak_cache.get(response.request) is None

    @deferred_f_from_coro_f
    async def test_stats_dynamic_deps(self, injector: Injector) -> None:
        def callback(response: DummyResponse, dd: DynamicDeps) -> None:
            pass

        response = get_response_for_testing(
            callback, meta={"inject": [Annotated[Cls1, 42], Cls2]}
        )
        assert response.request
        await injector.build_callback_dependencies(response.request, response)
        prefix = "poet/injector/"
        poet_stats = {
            name.replace(prefix, "")
            for name in injector.crawler.stats.get_stats()
            if name.startswith(prefix)
        }
        assert poet_stats == {
            "tests.test_injection.Cls1",
            "tests.test_injection.Cls2",
            "scrapy_poet.injection.DynamicDeps",
        }

    @deferred_f_from_coro_f
    async def test_po_provided_via_item(self) -> None:
        rules = [ApplyRule(Patterns(include=[]), use=TestItemPage, to_return=TestItem)]
        registry = RulesRegistry(rules=rules)
        injector = get_injector_for_testing({}, registry=registry)

        def callback(response: DummyResponse, item: TestItem) -> None:
            pass

        response = get_response_for_testing(callback)
        assert response.request
        await injector.build_callback_dependencies(response.request, response)
        key = "poet/injector/tests.test_injection.TestItemPage"
        assert key in set(injector.crawler.stats.get_stats())
        assert injector.weak_cache.get(response.request) is None


class TestInjectorOverrides:
    @pytest.mark.parametrize("override_should_happen", [True, False])
    @deferred_f_from_coro_f
    async def test_overrides(
        self,
        providers: dict[type[PageObjectInputProvider], int],
        override_should_happen: bool,
    ) -> None:
        domain = "example.com" if override_should_happen else "other-example.com"
        # The request domain is example.com, so overrides shouldn't be applied
        # when we configure them for domain other-example.com
        rules = [
            ApplyRule(Patterns([domain]), use=PriceInDollarsPO, instead_of=PricePO),
            ApplyRule(
                Patterns([domain]),
                use=OtherEurDollarRate,  # type: ignore[arg-type]
                instead_of=EurDollarRate,  # type: ignore[arg-type]
            ),
        ]
        registry = RulesRegistry(rules=rules)
        injector = get_injector_for_testing(providers, registry=registry)

        def callback(
            response: DummyResponse, price_po: PricePO, rate_po: EurDollarRate
        ) -> None:
            pass

        response = get_response_for_testing(callback)
        assert response.request
        kwargs = await injector.build_callback_dependencies(response.request, response)
        kwargs_types = {key: type(value) for key, value in kwargs.items()}
        price_po = kwargs["price_po"]
        item = price_po.to_item()

        if override_should_happen:
            assert kwargs_types == {
                "price_po": PriceInDollarsPO,
                "rate_po": OtherEurDollarRate,
            }
            # Note that OtherEurDollarRate don't have effect inside PriceInDollarsPO
            # because composability of overrides is forbidden
            assert item == {"price": 22 * 1.1, "currency": "$"}
        else:
            assert kwargs_types == {"price_po": PricePO, "rate_po": EurDollarRate}
            assert item == {"price": 22, "currency": "€"}


def test_load_provider_classes() -> None:
    provider_as_string = (
        f"{HttpResponseProvider.__module__}.{HttpResponseProvider.__name__}"
    )
    injector = get_injector_for_testing(
        {provider_as_string: 2, HttpResponseProvider: 1}
    )
    assert all(type(prov) is HttpResponseProvider for prov in injector.providers)
    assert len(injector.providers) == 2


def test_check_all_providers_are_callable() -> None:
    check_all_providers_are_callable([HttpResponseProvider(None)])  # type: ignore[arg-type]
    with pytest.raises(NonCallableProviderError) as exinf:
        check_all_providers_are_callable(
            [PageObjectInputProvider(None), HttpResponseProvider(None)]  # type: ignore[arg-type]
        )

    assert "PageObjectInputProvider" in str(exinf.value)
    assert "not callable" in str(exinf.value)


def test_is_class_provided_by_any_provider_fn(injector: Injector) -> None:
    providers = [
        get_provider({str})(injector),
        get_provider(lambda self, x: issubclass(x, InjectionError))(injector),
        get_provider(frozenset({int, float}))(injector),
    ]
    is_provided = is_class_provided_by_any_provider_fn(providers)
    is_provided_empty = is_class_provided_by_any_provider_fn([])

    for cls in [str, InjectionError, NonCallableProviderError, int, float]:
        assert is_provided(cls)
        assert not is_provided_empty(cls)

    for cls in [bytes, Exception]:
        assert not is_provided(cls)
        assert not is_provided_empty(cls)

    class WrongProvider(PageObjectInputProvider):
        # Lists are not allowed, only sets or funcs
        provided_classes = [str]  # type: ignore[assignment]

    with pytest.raises(MalformedProvidedClassesError):
        is_class_provided_by_any_provider_fn([WrongProvider(injector)])(str)


def get_provider_for_cache(
    classes: set[Any],
    a_name: str,
    content: str | None = None,
    error: type[Exception] = ValueError,
) -> type[PageObjectInputProvider]:
    class Provider(PageObjectInputProvider):
        name = a_name
        provided_classes = classes
        require_response = False

        def __init__(self, crawler: Any) -> None:
            self.crawler = crawler

        def __call__(self, to_provide: set[Any], request: Request) -> list[Any]:
            domain = get_domain(request.url)
            if not domain == "example.com":
                raise error(
                    f"Domain ({domain}) of URL ({request.url}) is not example.com"
                )
            return [cls(content) if content else cls() for cls in classes]

    return Provider


@pytest.mark.parametrize("cache_errors", [True, False])
@deferred_f_from_coro_f
async def test_cache(tmp_path: Path, cache_errors: bool) -> None:
    """
    In a first run, the cache is empty, and two requests are done, one with exception.
    In the second run we should get the same result as in the first run. The
    behaviour for exceptions vary if caching errors is disabled.
    """

    def validate_instances(instances: dict[Any, Any]) -> None:
        assert instances[Price].price == "price1"
        assert instances[Name].name == "name1"

    providers = {
        get_provider_for_cache({Price}, "price", content="price1"): 1,
        get_provider_for_cache({Name}, "name", content="name1"): 2,
    }

    cache = tmp_path / "cache"
    if cache.exists():
        print(f"Cache folder {cache} already exists. Weird. Deleting")
        shutil.rmtree(cache)
    settings = {"SCRAPY_POET_CACHE": cache, "SCRAPY_POET_CACHE_ERRORS": cache_errors}
    injector = get_injector_for_testing(providers, settings)

    def callback(response: DummyResponse, arg_price: Price, arg_name: Name) -> None:
        pass

    response = get_response_for_testing(callback)
    assert response.request
    plan = injector.build_plan(response.request)
    instances = await injector.build_instances_from_providers(
        response.request, response, plan
    )
    assert cache.exists()
    assert injector.weak_cache[response.request].keys() == {Price, Name}

    validate_instances(instances)

    # Changing the request URL below would result in the following error:
    #   <twisted.python.failure.Failure builtins.ValueError: The URL is not from
    #   example.com>>
    response.request = Request.replace(response.request, url="http://willfail.page/")
    plan = injector.build_plan(response.request)
    with pytest.raises(
        ValueError, match=r"\(http://willfail.page/\) is not example.com"
    ):
        await injector.build_instances_from_providers(response.request, response, plan)
    assert injector.weak_cache.get(response.request) is None

    # Different providers. They return a different result, but the cache data should prevail.
    providers = {
        get_provider_for_cache({Price}, "price", content="price2", error=KeyError): 1,
        get_provider_for_cache({Name}, "name", content="name2", error=KeyError): 2,
    }
    injector = get_injector_for_testing(providers, settings)

    response = get_response_for_testing(callback)
    assert response.request
    plan = injector.build_plan(response.request)
    instances = await injector.build_instances_from_providers(
        response.request, response, plan
    )
    assert injector.weak_cache[response.request].keys() == {Price, Name}

    validate_instances(instances)

    # If caching errors is disabled, then KeyError should be raised.
    Error = ValueError if cache_errors else KeyError
    response.request = Request.replace(response.request, url="http://willfail.page")
    plan = injector.build_plan(response.request)
    with pytest.raises(Error):
        await injector.build_instances_from_providers(response.request, response, plan)
    assert injector.weak_cache.get(response.request) is None


def test_dynamic_deps_factory_text() -> None:
    txt = Injector._get_dynamic_deps_factory_text(2)
    assert (
        txt
        == """def __create_fn__(type0, type1):
 def dynamic_deps_factory(arg0: type0, arg1: type1) -> DynamicDeps:
  return DynamicDeps({strip_annotated(type0): arg0, strip_annotated(type1): arg1})
 return dynamic_deps_factory"""
    )


def test_dynamic_deps_factory() -> None:
    fn = Injector._get_dynamic_deps_factory([int, Cls1])
    args = andi.inspect(fn)
    assert args == {
        "arg0": [int],
        "arg1": [Cls1],
    }
    c = Cls1()
    dd = fn(arg0=42, arg1=c)
    assert dd == {int: 42, Cls1: c}


def test_dynamic_deps_factory_annotated() -> None:
    fn = Injector._get_dynamic_deps_factory(
        [Annotated[Cls1, 42], Annotated[Cls2, "foo"]]
    )
    args = andi.inspect(fn)
    assert args == {
        "arg0": [Annotated[Cls1, 42]],
        "arg1": [Annotated[Cls2, "foo"]],
    }
    c1 = Cls1()
    c2 = Cls2()
    dd = fn(arg0=c1, arg1=c2)
    assert dd == {Cls1: c1, Cls2: c2}


def test_dynamic_deps_factory_bad_input() -> None:
    with pytest.raises(
        TypeError,
        match=re.escape(r"Expected a dynamic dependency type, got (<class 'int'>,)"),
    ):
        Injector._get_dynamic_deps_factory([(int,)])


@pytest.mark.parametrize(
    "dynamic_types",
    [
        [Cls1, Cls1],
        [Cls1, Annotated[Cls1, 42]],
    ],
)
def test_dynamic_deps_factory_duplicate_type(dynamic_types: list[Any]) -> None:
    message = f"Duplicate dynamic dependency type: {dynamic_types[1]!r}"
    with pytest.raises(ValueError, match=re.escape(message)):
        Injector._get_dynamic_deps_factory(dynamic_types)
