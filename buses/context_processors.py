def can_have_ads(path):
    return not (
        "/edit" in path
        or path.endswith(("/debug", "/block"))
        or "/blocks/" in path
        or path.startswith(
            ("/accounts/", "/fares/", "/sources/", "/journeys/", "/search", "/contact")
        )
        or "/tickets" in path
    )


def ad(request):
    if request.user.is_authenticated and not request.user.is_superuser:
        return {"ad": False}

    return {"ad": can_have_ads(request.path)}
