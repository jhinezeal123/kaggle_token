"""Small import targets for spawned SDK deadline tests.

Keep this module free of pytest/FastAPI imports so process-startup time is not
spent importing the full test module before a deliberately short deadline.
"""


def slow_local_http_request(url):
    import requests
    return requests.get(url).text


def exit_without_receipt():
    import os
    os._exit(17)
