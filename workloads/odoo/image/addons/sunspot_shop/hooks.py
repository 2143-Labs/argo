from odoo.fields import Command

# slug, SKU, name, target price, sold in collar sizes
PRODUCTS = [
    ("spot-mesh", "SUN-SPOT-MESH", "Spot Mesh", 120.00, True),
    ("spot-global", "SUN-SPOT-GLOBAL", "Spot Global", 210.00, True),
    ("spot-beacon", "SUN-SPOT-BEACON", "Spot Beacon", 60.00, False),
    ("battery-charger", "SUN-ACC-CHARGER", "Battery charger", 24.99, False),
    ("spare-strap", "SUN-ACC-STRAP", "Spare strap", 19.99, False),
]
SIZES = [("Small", "S"), ("Large", "L")]


def post_init_hook(env):
    """Create the storefront's products, once, when the addon is installed.

    Prices, names and publishing then come from the sunspot repo's
    manufacturing/odoo/products.toml; module updates do not run this again.
    """
    size = env["product.attribute"].create(
        {
            "name": "Size",
            "create_variant": "always",
            "value_ids": [
                Command.create({"name": name, "sequence": sequence})
                for sequence, (name, _code) in enumerate(SIZES, start=1)
            ],
        }
    )
    Template = env["product.template"]
    for sort, (slug, sku, name, price, sized) in enumerate(PRODUCTS, start=1):
        values = {
            "name": name,
            "type": "consu",
            "list_price": price,
            "sale_ok": True,
            "purchase_ok": True,
            "is_published": True,
            "sunspot_shop_slug": slug,
            "sunspot_shop_sort": sort * 10,
        }
        if "is_storable" in Template._fields:  # added by stock
            values["is_storable"] = True
        if sized:
            values["attribute_line_ids"] = [
                Command.create(
                    {
                        "attribute_id": size.id,
                        "value_ids": [Command.set(size.value_ids.ids)],
                    }
                )
            ]
        template = Template.create(values)
        if not sized:
            template.default_code = sku
            continue
        for variant in template.product_variant_ids:
            value = variant.product_template_attribute_value_ids.name
            variant.default_code = "%s-%s" % (sku, dict(SIZES)[value])
