"""Resolve a container image tag to a digest with the registry HTTP API.

This follows the OCI distribution spec: ``HEAD /v2/<repo>/manifests/<tag>``,
with an anonymous bearer token when the registry asks for one (Docker Hub, GHCR,
Quay). The digest is the ``Docker-Content-Digest`` header.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

import httpx

from nipoppy_pipeline_tools.images import DOCKER_HUB, DOCKER_SCHEME, normalize_image

# Docker Hub serves its registry API from another host.
DOCKER_HUB_API_HOST = "registry-1.docker.io"
MANIFEST_MEDIA_TYPES = (
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
)
TIMEOUT_SECONDS = 15.0
_AUTH_PARAM = re.compile(r'(\w+)="([^"]*)"')
# Repository path and tag or digest grammar of the OCI distribution spec.
_REPOSITORY = re.compile(
    r"^[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*(?:/[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*)*$"
)
_TAG = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,127}$")
_DIGEST = re.compile(r"^[a-z0-9]+(?:[.+_-][a-z0-9]+)*:[A-Za-z0-9=_-]+$")


class ImageNotFoundError(Exception):
    """The registry says the image tag doesn't exist or can't be pulled."""


class RegistryUnavailableError(Exception):
    """The registry can't be reached or didn't give an answer."""


class UnresolvableImageError(ValueError):
    """The image URI has no digest to resolve: not docker://, or unrendered."""


@dataclass(frozen=True)
class ImageReference:
    """A Docker image split into registry, repository and tag or digest."""

    registry: str
    repository: str
    reference: str

    @property
    def name(self) -> str:
        """Return the normalized repository, e.g. ``docker.io/nipreps/fmriprep``."""
        return f"{self.registry}/{self.repository}"


def parse_image(uri: str) -> ImageReference | None:
    """Split a ``docker://`` image ``uri``; return None for other schemes.

    The tag defaults to ``latest``. The repository is normalized like
    :func:`~nipoppy_pipeline_tools.images.normalize_image`.
    """
    stripped = uri.strip()
    if "://" in stripped and not stripped.lower().startswith(DOCKER_SCHEME):
        return None
    name = normalize_image(stripped)
    registry, _, repository = name.partition("/")
    image = stripped[len(DOCKER_SCHEME) :] if "://" in stripped else stripped
    if "@" in image:
        reference = image.split("@", 1)[1]
    else:
        last = image.rsplit("/", 1)[-1]
        reference = last.split(":", 1)[1] if ":" in last else "latest"
    return ImageReference(registry, repository, reference)


def resolve_uri(uri: str) -> str:
    """Return image ``uri`` pinned to its digest, as ``repository@sha256:...``.

    Raises UnresolvableImageError if ``uri`` has unresolved ``[[variables]]`` or
    isn't a ``docker://`` image, and the errors of :func:`resolve_digest`.
    """
    if "[[" in uri:
        raise UnresolvableImageError(f"The image {uri} has unresolved variables.")
    image = parse_image(uri)
    if image is None:
        raise UnresolvableImageError(f"The image {uri} isn't a docker:// image.")
    return f"{image.name}@{resolve_digest(image)}"


def resolve_digest(
    image: ImageReference, transport: httpx.BaseTransport | None = None
) -> str:
    """Return the manifest digest of ``image``, e.g. ``sha256:...``.

    Raises
    ------
    ImageNotFoundError
        If the reference is malformed, or the registry says the tag doesn't
        exist or can't be pulled anonymously.
    RegistryUnavailableError
        If the registry can't be reached, rate-limits or fails.
    """
    reference_pattern = _DIGEST if ":" in image.reference else _TAG
    if not _REPOSITORY.match(image.repository) or not reference_pattern.match(
        image.reference
    ):
        raise ImageNotFoundError(
            f"{image.name}:{image.reference} isn't a valid image reference."
        )
    host = DOCKER_HUB_API_HOST if image.registry == DOCKER_HUB else image.registry
    url = f"https://{host}/v2/{image.repository}/manifests/{image.reference}"
    headers = {"Accept": ", ".join(MANIFEST_MEDIA_TYPES)}
    try:
        with httpx.Client(
            transport=transport, timeout=TIMEOUT_SECONDS, follow_redirects=True
        ) as client:
            response = client.head(url, headers=headers)
            if response.status_code == 401:
                token = _token(client, response, image)
                headers["Authorization"] = f"Bearer {token}"
                response = client.head(url, headers=headers)
            _raise_for_status(response, image)
            digest = response.headers.get("Docker-Content-Digest")
            if digest:
                return digest
            response = client.get(url, headers=headers)
            _raise_for_status(response, image)
            return "sha256:" + hashlib.sha256(response.content).hexdigest()
    except httpx.HTTPError as error:
        raise RegistryUnavailableError(f"{host}: {error!r}") from error


def _token(
    client: httpx.Client, response: httpx.Response, image: ImageReference
) -> str:
    """Get an anonymous pull token from the realm in ``WWW-Authenticate``."""
    challenge = response.headers.get("WWW-Authenticate", "")
    scheme, _, params = challenge.partition(" ")
    if scheme.lower() != "bearer":
        raise ImageNotFoundError(
            f"{image.name} needs credentials ({challenge or 'no challenge'})."
        )
    values = dict(_AUTH_PARAM.findall(params))
    if "realm" not in values:
        raise RegistryUnavailableError(f"No token realm in {challenge!r}.")
    query = {"scope": values.get("scope", f"repository:{image.repository}:pull")}
    if "service" in values:
        query["service"] = values["service"]
    token_response = client.get(values["realm"], params=query)
    _raise_for_status(token_response, image)
    data = token_response.json()
    token = data.get("token") or data.get("access_token")
    if not token:
        raise RegistryUnavailableError(f"No token from {values['realm']}.")
    return token


def _raise_for_status(response: httpx.Response, image: ImageReference) -> None:
    status = response.status_code
    if status < 400:
        return
    if status in (400, 404):
        raise ImageNotFoundError(
            f"{image.name}:{image.reference} doesn't exist in the registry."
        )
    if status in (401, 403):
        raise ImageNotFoundError(
            f"{image.name}:{image.reference} doesn't exist or isn't public "
            f"(HTTP {status})."
        )
    raise RegistryUnavailableError(f"{response.url} returned HTTP {status}.")
