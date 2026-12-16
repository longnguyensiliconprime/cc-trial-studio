from django.apps import AppConfig


class BookingsConfig(AppConfig):
    name = "bookings"

    def ready(self):
        from django.db.models.signals import pre_save

        from bookings import class_changes
        from bookings.models import Booking

        pre_save.connect(class_changes.inherit_window, sender=Booking, dispatch_uid="f3b_inherit_window")
