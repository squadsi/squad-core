from django.db import models


class TimeStamped(models.Model):
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        abstract = True


class Customer(TimeStamped):
    name = models.CharField(max_length=80)

    class Meta:
        db_table = "customers"


class Product(models.Model):
    sku = models.CharField(max_length=20)
    stock = models.IntegerField(default=0)


class Order(TimeStamped):
    customer = models.ForeignKey(Customer, related_name="orders", on_delete=models.CASCADE)
    status = models.CharField(max_length=20)

    def mark_paid(self):
        self.status = "paid"
        self.save()
        Payment.objects.create(order=self)


class OrderItem(models.Model):
    order = models.ForeignKey("Order", on_delete=models.CASCADE)
    product = models.ForeignKey(Product, on_delete=models.PROTECT)
    qty = models.IntegerField()


class Payment(models.Model):
    order = models.OneToOneField(Order, on_delete=models.CASCADE)
