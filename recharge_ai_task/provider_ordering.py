"""Pure provider tab ordering rules shared by UI components and tests."""

from .config import PROVIDER_SHORT_NAMES

PROVIDER_LABELS = {'all': 'All', **PROVIDER_SHORT_NAMES}


def ordered_provider_keys(names=PROVIDER_LABELS, total_counts=None, target_counts=None):
    """Return provider keys with All pinned, then by item counts or display name.

    ``total_counts`` includes every item shown for a provider, including quota
    pings. ``target_counts`` supplies the secondary chat/target count.
    """
    providers = [key for key in names if key != 'all']
    if total_counts is None:
        providers.sort(key=lambda key: (names[key].casefold(), key))
    else:
        total_counts = total_counts or {}
        target_counts = target_counts or {}
        providers.sort(key=lambda key: (-total_counts.get(key, 0),
                                        -target_counts.get(key, 0),
                                        names[key].casefold(), key))
    return (['all'] if 'all' in names else []) + providers
