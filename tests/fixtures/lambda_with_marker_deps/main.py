"""
Lambda fixture that imports PyGithub 2.11.0 (issue #43).

PyGithub 2.11.0 declares ``typing-extensions>=4.5.0; python_version < "3.13"`` and imports it on
Python 3.12. A python3.12 package that pip built on Python 3.13 or newer lacks typing-extensions,
and importing this module fails with ``No module named 'typing_extensions'`` before the handler runs.
"""

import json
from importlib.metadata import version

import github  # noqa: F401  # pylint: disable=unused-import


def lambda_handler(event: dict, context: object) -> dict:
    """
    Return the installed PyGithub and typing-extensions versions.

    Reaching the handler at all proves the package imports on the runtime.

    :param dict event: Lambda event object (unused)
    :param LambdaContext context: Lambda context object (unused)
    :return: Response dictionary with the versions found in the package
    :rtype: dict
    """
    return {
        "statusCode": 200,
        "body": json.dumps(
            {
                "success": True,
                "pygithub_version": version("PyGithub"),
                "typing_extensions_version": version("typing_extensions"),
            }
        ),
    }
