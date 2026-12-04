"""Stable per-slot endpoints shared by workers, admission and recovery.

Slots 1 and 2 retain their original identities. New slots avoid existing service
ports and Linux's usual ephemeral range; they bind loopback only.
"""
import ipaddress

MAX_SLOTS = 200
DOCKER_SUBNET_POOL = ipaddress.IPv4Network('10.253.0.0/20')


def valid_slot(slot, allow_legacy=False):
    return type(slot) is int and (0 if allow_legacy else 1) <= slot <= MAX_SLOTS


def slot_ports(slot):
    if not valid_slot(slot, allow_legacy=True):
        raise ValueError('invalid native execution slot')
    if slot <= 2:
        return 8082 + slot, 38983 + slot
    return 21100 + slot, 22100 + slot


def slot_subnet(slot):
    if not valid_slot(slot):
        raise ValueError('invalid native execution slot')
    return str(ipaddress.IPv4Network((int(DOCKER_SUBNET_POOL.network_address) + (slot - 1) * 16, 28)))
