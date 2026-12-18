# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Methods for routing packageables to the appropriate packager."""

from __future__ import annotations

import collections
import copy
import datetime
import os
import re
from collections.abc import Sequence

from xmanager import xm
from xmanager.bazel import client as bazel_client
from xmanager.xm_local import executables, executors as local_executors
from xmanager.xm_local.packaging import bazel_tools, cloud as cloud_packaging

from xm_cloud import executor

_OCI_HOST_RE = re.compile(
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*",
    re.ASCII,
)
_OCI_PATH_SEGMENT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*", re.ASCII)
_OCI_TAG_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", re.ASCII)
_UNSAFE_TAG_CHARS_RE = re.compile(r"[^A-Za-z0-9_.-]+")


def _validate_path_segments(segments: Sequence[str], field_name: str) -> None:
    """Validates OCI slash-separated ASCII path segments without echoing input."""
    for segment in segments:
        if segment in {"", ".", ".."} or not _OCI_PATH_SEGMENT_RE.fullmatch(segment):
            raise ValueError(
                f"Invalid {field_name}: must contain ASCII OCI path segments without "
                "whitespace, control characters, traversal, or credentials"
            )


def _validate_registry(registry: str) -> str:
    """Validates and normalizes an OCI container registry host[:port][/path]."""
    cleaned = registry.rstrip("/")
    if not cleaned:
        raise ValueError("Invalid container_registry: must not be empty")
    host_port, *path_segments = cleaned.split("/")
    host, sep, port_str = host_port.partition(":")
    if not _OCI_HOST_RE.fullmatch(host):
        raise ValueError(
            "Invalid container_registry: must start with an ASCII hostname[:port] "
            "without scheme, credentials, leading '-', or control characters"
        )
    if sep and (
        not port_str.isascii() or not port_str.isdigit() or not (1 <= int(port_str) <= 65535)
    ):
        raise ValueError("Invalid container_registry: port must be an integer in 1..65535")
    _validate_path_segments(path_segments, "container_registry")
    return cleaned


def _validate_image_name(image_name: str) -> str:
    """Validates an OCI container image name component."""
    if not image_name:
        raise ValueError("Invalid image_name: must not be empty")
    _validate_path_segments(image_name.split("/"), "image_name")
    return image_name


def _validate_image_tag(image_tag: str) -> str:
    """Validates an explicit OCI container image tag."""
    if not _OCI_TAG_RE.fullmatch(image_tag):
        raise ValueError(
            "Invalid image_tag: must be 1-128 ASCII characters matching [A-Za-z0-9_][A-Za-z0-9_.-]*"
        )
    return image_tag


def _default_image_tag() -> str:
    """Builds a safe OCI image tag from the current UTC timestamp and sanitized USER."""
    timestamp = datetime.datetime.now(datetime.UTC).strftime("%Y%m%d-%H%M%S")
    raw_user = os.environ.get("USER") or ""
    sanitized_user = _UNSAFE_TAG_CHARS_RE.sub("-", raw_user).strip(".-")
    if not sanitized_user:
        return timestamp
    return f"{timestamp}-{sanitized_user}"[:128]


def _get_push_image_tag(packageable: xm.Packageable) -> str | None:
    """Gets the push_image_tag from the packageable's executor spec."""
    if not isinstance(packageable.executor_spec, executor.KubernetesJobExecutorSpec):
        return None
    executor_spec = packageable.executor_spec
    if not executor_spec.container_registry:
        return None
    registry = _validate_registry(executor_spec.container_registry)
    image_name = _validate_image_name(executor_spec.image_name or packageable.executable_spec.name)
    image_tag = (
        _validate_image_tag(executor_spec.image_tag)
        if executor_spec.image_tag is not None
        else _default_image_tag()
    )
    return f"{registry}/{image_name}:{image_tag}"


def _convert_to_local_executor_spec(packageable: xm.Packageable) -> xm.Packageable:
    """Converts a packageable with a KubernetesJobExecutorSpec to KubernetesSpec."""
    # If the executor spec is not a KubernetesJobExecutorSpec, return the
    # packageable as-is. If there is an unsupported executor spec type, the
    # packaging router will raise an error, but there is no need to check for it
    # again here.
    if not isinstance(packageable.executor_spec, executor.KubernetesJobExecutorSpec):
        return packageable
    converted = copy.copy(packageable)
    converted.executor_spec = local_executors.KubernetesSpec(
        push_image_tag=_get_push_image_tag(packageable),
    )
    return converted


def _packaging_router(
    built_targets: bazel_tools.TargetOutputs, packageable: xm.Packageable
) -> executables.GoogleContainerRegistryImage:
    """Routes a packageable to the appropriate packaging mechanism."""
    match packageable.executor_spec:
        case executor.KubernetesJobExecutorSpec():
            # Convert the KubernetesJobExecutorSpec to a KubernetesSpec so that it can
            # be used with the xm_local packaging code without adding a dependency on
            # xm_cloud there. This does not impact the actual executor for the job.
            packageable = _convert_to_local_executor_spec(packageable)
        case _:
            raise TypeError(
                "Unsupported executor specification: "
                f"{type(packageable.executor_spec).__qualname__} "
                f"(executable_spec: {type(packageable.executable_spec).__qualname__})"
            )

    match packageable.executable_spec:
        case xm.Container() | xm.Dockerfile() | xm.BazelContainer() | xm.PythonContainer():
            return cloud_packaging.package_cloud_executable(
                built_targets,
                packageable,
                packageable.executable_spec,
            )
        case _:
            # TODO: fix support for other packageable types.
            raise TypeError(
                "Unsupported packageable type for KubernetesJobExecutorSpec: "
                f"{type(packageable.executable_spec).__qualname__}"
            )


_ArgsToTargets = dict[tuple[str, ...], list[bazel_client.BazelTarget]]


def package(packageables: Sequence[xm.Packageable]) -> Sequence[xm.Executable]:
    """Routes packageables to an appropriate packaging mechanism.

    Args:
        packageables: Packageables targeting `KubernetesJobExecutorSpec`.

    Returns:
        Packaged `xm.Executable` objects in the same order as `packageables`.

    Raises:
        TypeError: If a packageable has an unsupported `executor_spec` or
            `executable_spec`.
        ValueError: If image reference fields are invalid or Bazel returns a
            mismatched number of build outputs.
    """
    built_targets: bazel_tools.TargetOutputs = {}
    bazel_targets = bazel_tools.collect_bazel_targets(packageables)

    if bazel_targets:
        bazel_service = bazel_tools.local_bazel_service()

        args_to_targets: _ArgsToTargets = collections.defaultdict(list)
        for target in bazel_targets:
            args_to_targets[target.bazel_args].append(target)

        for args, targets in args_to_targets.items():
            outputs = bazel_service.build_targets(
                labels=tuple(target.label for target in targets),
                bazel_args=args,
            )
            for target, output in zip(targets, outputs.resources, strict=True):
                built_targets[target] = output

    return [_packaging_router(built_targets, packageable) for packageable in packageables]
