"""Filters the shared Jinja templates need when rendered by Ansible."""

import ipaddress


class FilterModule:
    def filters(self):
        return {"network": lambda ip: str(ipaddress.ip_interface(ip).network)}
