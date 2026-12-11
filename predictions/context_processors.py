from django.conf import settings


def site_flags(request):
    """Site-wide switches the templates need on every page."""
    return {"vip_on_sale": getattr(settings, "VIP_ON_SALE", False)}
