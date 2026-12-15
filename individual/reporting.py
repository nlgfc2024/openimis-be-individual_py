"""Report fields of an individual, indexed for the OpenSearch dashboards; kept apart from documents.py so they
can be tested."""

# Malawi hierarchy, top-down: District, TA, GVH, Village
LEVELS = (("R", "district"), ("D", "ta"), ("W", "gvh"), ("V", "village"))


def location_levels(location):
    """{district, ta, gvh, village}: code and name of the location and each level above it (None when missing)."""
    chain = {}
    while location is not None and location.type not in chain:
        chain[location.type] = location
        location = location.parent
    return {name: {"code": chain[level].code, "name": chain[level].name} if level in chain else None
            for level, name in LEVELS}
