from __future__ import annotations

import importlib
from typing import Any

from ray import serve
from ray.serve.deployment import Application

from cortexgrid._model_scheduler import model_autoscaling_config
from cortexgrid.model_serving.deployment_key import DeploymentKey
from cortexgrid.serve import ingress_app


# Requests one replica handles at once before Ray queues the rest.
_MAX_ONGOING_REQUESTS = 100

class _IngressOnReplica:
    _serve_app: type

    def __new__(cls, *args: Any, **kwargs: Any) -> Any:
        # Applied for its side effect on the route methods; the wrapper it
        # returns is not needed.
        serve.ingress(ingress_app(cls._serve_app))(cls._serve_app)
        return super().__new__(cls)


def build(args: dict[str, Any]) -> Application:
    module_name, class_name = args["class_import_path"].split(":")
    serve_app = getattr(importlib.import_module(module_name), class_name)
    # Models saved with a class wrapped by ray.serve.ingress itself carry no
    # mark and are deployed as they are.
    app = ingress_app(serve_app)
    if app is not None:
        on_replica = type(
            serve_app.__name__,
            (_IngressOnReplica, serve_app),
            {"_serve_app": serve_app},
        )
        serve_app = serve.ingress(app)(on_replica)
    return serve.deployment(serve_app).options(
        # This builder ships in the bundle, frozen at save time, while `args`
        # come from the cortexgrid that deploys it; one older than the bundle
        # sends neither key.
        autoscaling_config=model_autoscaling_config(
            args.get("num_replicas", 1), args.get("required_apps", [])
        ),
        # Ray 2.32 lowered the default from 100 to 5; keep what serve-apps
        # had on Ray 2.9.
        max_ongoing_requests=_MAX_ONGOING_REQUESTS,
        ray_actor_options=args.get("ray_actor_options", {}),
    ).bind(
        DeploymentKey(
            args["family"],
            args["suffix"],
            args["run_name"],
            args.get("config_fingerprint", ""),
        )
    )
