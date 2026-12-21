from django.db.models import F

from .models import Product


def restock(product_id, qty):
    """Delete stale reservations from a cache, then restock the product."""
    Product.objects.filter(pk=product_id).update(stock=F("stock") + qty)


class Reporting:
    """Select the best report from the list of available reports."""

    def low_stock(self):
        return list(Product.objects.filter(stock__lt=5).values_list("sku", flat=True))
