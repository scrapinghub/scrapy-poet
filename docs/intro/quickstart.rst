.. _quickstart:

==========
Quickstart
==========

.. note::

    Complete the :ref:`Setup <setup>` page first. It explains how to install
    and enable ``scrapy-poet`` in a Scrapy project.

This page shows a recommended way to structure a ``scrapy-poet`` project
when scraping product pages.

Suggested usage
===============

A typical project has:

* item classes that define the data to extract;
* page objects for listing and detail pages;
* fields that extract item attributes;
* URL rules that associate page objects with websites; and
* spiders that coordinate requests and return items.

Keep crawling logic in the spider and extraction logic in page objects. Even
when a listing page only needs one selector, represent it with a page object.
This keeps the spider independent from the website structure and makes the
extraction logic reusable and testable.

This example uses the modern asynchronous Scrapy callback style.

The example assumes a project with a structure similar to this:

.. code-block:: text

    myproject/
    ├── items.py
    ├── pages/
    │   ├── __init__.py
    │   └── products.py
    ├── spiders/
    │   ├── __init__.py
    │   └── products.py
    └── settings.py

The ``pages/`` directory must be a Python package, so include an
``__init__.py`` file.

Make sure the module containing the page objects is included in
:setting:`SCRAPY_POET_DISCOVER`. For the structure above, add the following
to ``settings.py``:

.. code-block:: python

    SCRAPY_POET_DISCOVER = ["myproject.pages"]

Define the item
===============

First, define the data that the product page should return. ``attrs`` is used
here to create a typed item class, but other item types supported by
``itemadapter`` can also be used.

.. code-block:: python

    from attrs import define


    @define
    class Product:
        url: str
        name: str
        price: str
        sku: str | None
        image_urls: list[str]

Create page objects
===================

Create one page object for the product listing and another for product detail
pages. The listing page extracts URLs for the spider to follow. The detail
page declares that it returns ``Product`` and uses ``@field`` methods to
populate the item attributes.

.. code-block:: python

    from web_poet import Returns, WebPage, field, handle_urls

    from myproject.items import Product


    @handle_urls("example.com/products")
    class ProductListPage(WebPage):
        def product_urls(self) -> list[str]:
            return self.css("a.product-card::attr(href)").getall()


    @handle_urls("example.com/product/")
    class ProductPage(WebPage, Returns[Product]):
        @field
        def url(self) -> str:
            return str(self.response.url)

        @field
        def name(self) -> str:
            return self.css("h1.product-name::text").get("")

        @field
        def price(self) -> str:
            return self.css(".price::text").get("")

        @field
        def sku(self) -> str | None:
            return self.css("[data-product-sku]::attr(data-product-sku)").get()

        @field
        def image_urls(self) -> list[str]:
            return [
                str(self.urljoin(src))
                for src in self.css(".product-gallery img::attr(src)").getall()
            ]

``@handle_urls`` registers each page object for matching URLs. ``Returns[Product]``
tells ``scrapy-poet`` that ``ProductPage`` can provide a ``Product`` item.
The page object does not need ``@attrs.define`` because it has no additional
injected attributes. Add it when declaring required inputs such as
``HttpClient``.

Use the page objects from a spider
==================================

The spider only coordinates the requests. It does not contain selectors or
product extraction logic.

.. code-block:: python

    import scrapy

    from myproject.items import Product
    from myproject.pages.products import ProductListPage


    class ProductSpider(scrapy.Spider):
        name = "products"

        async def start(self):
            yield scrapy.Request(
                "https://example.com/products",
                callback=self.parse_listing,
            )

        async def parse_listing(self, response, page: ProductListPage):
            for url in page.product_urls():
                yield response.follow(url, callback=self.parse_product)

        async def parse_product(self, response, item: Product):
            yield item

The ``ProductListPage`` dependency is created for ``parse_listing`` from the
current response. For the product detail callback, ``scrapy-poet`` matches the
URL and requested ``Product`` item to ``ProductPage``, builds the item from its
fields, and injects it into ``parse_product``.

Next steps
==========

Adapt the example to the target website by replacing the URL patterns,
selectors, and item fields. Add a separate page object when the target site
has another page type, such as search results or category pages. If a listing
spans multiple pages, keep pagination URL extraction in the listing page
object and request scheduling in the spider.

For page objects that need additional requests, declare an ``HttpClient``
input and use it from an asynchronous field. See :ref:`intro-additional-requests`
for an example. For more information about URL rules and item returns, see
:ref:`rules-from-web-poet`.
