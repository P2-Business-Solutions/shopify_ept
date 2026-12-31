"""The only Shopify operations available to the price update queue."""
import re
from decimal import Decimal, InvalidOperation

import requests


READ_PRICES = """
query ReadPrices($ids: [ID!]!) {
  shop { id currencyCode ianaTimezone }
  nodes(ids: $ids) {
    ... on ProductVariant { id sku price product { id status } }
  }
}
"""

WRITE_PRICES = """
mutation WritePrices($productId: ID!, $variants: [ProductVariantsBulkInput!]!) {
  productVariantsBulkUpdate(productId: $productId, variants: $variants, allowPartialUpdates: false) {
    productVariants { id price }
    userErrors { field message }
  }
}
"""


class PriceError(Exception):
    """An error safe to show on the run, without HTTP headers or credentials."""


class TemporaryPriceError(PriceError):
    """Retry only after reading the current prices again."""


def money(value):
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        raise PriceError("Invalid price.") from None
    if not amount.is_finite():
        raise PriceError("Invalid price.")
    return amount


def gid(kind, identifier):
    if not re.fullmatch(r'[1-9][0-9]*', str(identifier)):
        raise PriceError("Invalid Shopify %s ID." % kind)
    return 'gid://shopify/%s/%s' % (kind, identifier)


class PriceClient:
    """Use a per-store token and a bounded timeout without changing the SDK session."""

    def __init__(self, instance):
        host = re.fullmatch(r'(?:https://)?([a-z0-9-]+\.myshopify\.com)/?',
                            instance.shopify_host.strip(), re.I)
        if not host or not instance.shopify_password:
            raise PriceError("Check the Shopify instance's myshopify.com host and access token.")
        self.url = 'https://%s/admin/api/2026-07/graphql.json' % host.group(1)
        self.token = instance.shopify_password

    def _request(self, query, variables):
        try:
            response = requests.post(
                self.url, json={'query': query, 'variables': variables},
                headers={'X-Shopify-Access-Token': self.token},
                timeout=(5, 15), allow_redirects=False,
            )
            if response.status_code == 429 or response.status_code >= 500:
                raise TemporaryPriceError("Shopify is busy (HTTP %s)." % response.status_code)
            if response.status_code != 200:
                raise PriceError("Shopify returned HTTP %s. Check access to products." % response.status_code)
            body = response.json()
        except (requests.RequestException, ValueError):
            raise TemporaryPriceError("No valid Shopify response. Check the connection.") from None
        if not isinstance(body, dict):
            raise TemporaryPriceError("Invalid Shopify response.")
        errors = body.get('errors')
        if errors:
            if all((e.get('extensions') or {}).get('code') in ('THROTTLED', 'INTERNAL_SERVER_ERROR')
                   for e in errors):
                raise TemporaryPriceError("Shopify throttled the request or had a temporary error.")
            raise PriceError(errors[0].get('message') or "Shopify rejected the request.")
        if not isinstance(body.get('data'), dict):
            raise TemporaryPriceError("Missing Shopify response data.")
        return body['data']

    def read(self, variant_ids):
        ids = [gid('ProductVariant', variant_id) for variant_id in variant_ids]
        data = self._request(READ_PRICES, {'ids': ids})
        shop = data.get('shop') or {}
        nodes = data.get('nodes')
        if not shop.get('id') or not isinstance(nodes, list) or len(nodes) != len(ids):
            raise TemporaryPriceError("Incomplete Shopify price lookup.")
        return shop, {node['id']: node for node in nodes if node and node.get('id') in ids}

    def write(self, product_id, prices):
        # Construct each input from two scalars. Never serialize a product, a record,
        # or a dict received from Shopify, even when retrying a request.
        variants = []
        for variant_id, price in prices.items():
            amount = money(price)
            if amount <= 0:
                raise PriceError("The new price must be positive.")
            variants.append({'id': gid('ProductVariant', variant_id), 'price': format(amount, 'f')})
        data = self._request(WRITE_PRICES, {
            'productId': gid('Product', product_id), 'variants': variants,
        })
        result = data.get('productVariantsBulkUpdate') or {}
        if result.get('userErrors'):
            raise PriceError(' '.join(error['message'] for error in result['userErrors']))
        if result.get('userErrors') != []:
            raise TemporaryPriceError("Shopify did not confirm the price update.")
        confirmed = {node['id']: money(node.get('price'))
                     for node in result.get('productVariants') or [] if node and node.get('id')}
        if confirmed != {item['id']: money(item['price']) for item in variants}:
            raise TemporaryPriceError("Shopify did not confirm every new price.")
