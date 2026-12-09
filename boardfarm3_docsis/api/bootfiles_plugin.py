"""Boardfarm DOCSIS API plugin: the boot-file editor routes (``/docsis/bootfiles``).

A separate entry point (``docsis_bootfiles_api``) from ``docsis_api`` on purpose:
deployments disable ``docsis_api`` (its generated template and use-case routes)
through ``BOARDFARM_API_DISABLED_PLUGINS``, while these routes stay on.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from pluggy import HookimplMarker

if TYPE_CHECKING:
    from boardfarm3.api.routers import RouterBundle

hookimpl_api = HookimplMarker("boardfarm_api")


@hookimpl_api
def boardfarm_add_api_routers() -> list[RouterBundle]:
    """Return the boot-file router under the ``docsis`` namespace.

    :return: one RouterBundle for the ``docsis`` namespace
    :rtype: list[RouterBundle]
    """
    # pylint: disable=import-outside-toplevel
    from boardfarm3.api.routers import RouterBundle

    from boardfarm3_docsis.api.bootfiles import bootfiles_router

    return [RouterBundle(namespace="docsis", routers=[bootfiles_router])]
