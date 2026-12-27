{
    "name": "Payment Provider: BTCPay",
    "summary": "Monero payments through a self-hosted BTCPay Server",
    "version": "18.0.1.0.0",
    "license": "AGPL-3",
    "author": "2143 Labs",
    "category": "Accounting/Payment Providers",
    "depends": ["account_payment", "sale"],
    "data": ["data/payment_data.xml"],
    "post_init_hook": "post_init_hook",
    "uninstall_hook": "uninstall_hook",
    "installable": True,
    "application": False,
}
