import hashlib

import pytest

from lab_tracker.artifact_resolution import (
    HttpResolver,
    ResolutionStatus,
    ResolverRegistry,
    default_registry,
)
from lab_tracker.models import ExternalArtifactReference
from lab_tracker.outbound_http import (
    ApprovedSocketAddress,
    OutboundHttpPolicy,
    OutboundHttpTransportError,
)
from tests.artifacts.resolution.helpers import (
    _PUBLIC_HTTP_IP,
    _registered_http_target,
    _safe_http_resolver,
    _sha256,
)
from tests.support.http import (
    FakeAddressResolver,
    FakeClock,
    FakeHttpResponse,
    FakeSafeHttpClient,
)


def _http_ref(
    url: str, content_hash: str, *, source_system: str = "http"
) -> ExternalArtifactReference:
    return ExternalArtifactReference(
        source_system=source_system, uri=url, content_hash=content_hash
    )


def test_http_resolver_verifies_matching_body():
    body = b"flow cytometry export"
    response = FakeHttpResponse(
        headers={"content-type": "text/csv; charset=utf-8"},
        chunks=(body,),
    )
    resolver, client, dns = _safe_http_resolver(response)

    result = resolver.resolve(_http_ref("https://store.example/sample.csv", _sha256(body)))

    assert result.status is ResolutionStatus.VERIFIED
    assert result.content == body
    assert result.size_bytes == len(body)
    assert result.content_type == "text/csv"
    assert response.closed is True
    assert dns.calls == [("store.example", 443)]
    assert client.calls[0][0] == "GET"
    assert client.calls[0][1].addresses == (ApprovedSocketAddress.from_ip(_PUBLIC_HTTP_IP, 443),)


def test_registered_http_store_resolves_beneath_prefix_with_logical_identity():
    body = b"registered HTTP artifact"
    resolver, client, dns = _safe_http_resolver(
        FakeHttpResponse(
            headers={"content-type": "application/octet-stream"},
            chunks=(body,),
        )
    )
    target = _registered_http_target(
        locator="nested/file name.bin",
        content_hash=_sha256(body),
    )

    result = ResolverRegistry([resolver]).resolve_http_store(target)

    assert result.status is ResolutionStatus.VERIFIED
    assert result.content == body
    assert result.source_system == "store"
    assert result.uri == "store://web/nested/file%20name.bin"
    assert result.to_json_dict()["uri"] == result.uri
    assert dns.calls == [("store.example", 443)]
    assert client.calls[0][1].absolute_url == ("https://store.example/base/nested/file%20name.bin")


def test_registered_http_store_allows_same_prefix_redirect_and_keeps_identity():
    body = b"moved within registered HTTP prefix"
    resolver, client, dns = _safe_http_resolver(
        FakeHttpResponse(
            status_code=302,
            headers={"location": "/base/archive/final.bin"},
        ),
        FakeHttpResponse(chunks=(body,)),
    )
    target = _registered_http_target(content_hash=_sha256(body))

    result = ResolverRegistry([resolver]).resolve_http_store(target)

    assert result.status is ResolutionStatus.VERIFIED
    assert result.uri == "store://web/nested/artifact.bin"
    assert result.content == body
    assert dns.calls == [
        ("store.example", 443),
        ("store.example", 443),
    ]
    assert [call[1].absolute_url for call in client.calls] == [
        "https://store.example/base/nested/artifact.bin",
        "https://store.example/base/archive/final.bin",
    ]


@pytest.mark.parametrize(
    "location",
    (
        "/baseevil/secret.bin",
        "/base/../secret.bin",
        "/base/%2e%2e/secret.bin",
        "/base/..%EF%BC%8Fsecret.bin",
        "/base/%EF%BC%8E%EF%BC%8E/secret.bin",
        "/base/%EF%BC%852e%EF%BC%852e/secret.bin",
        "https://archive.example/base/secret.bin",
        "/base/nested\\..\\secret.bin",
        "/base/nested;parameter/secret.bin",
        "/base/nested%EF%BC%9Bparameter/secret.bin",
        "?token=secret",
        "#fragment",
    ),
)
def test_registered_http_store_rejects_redirect_escape_before_second_hop_io(
    location: str,
):
    resolver, client, dns = _safe_http_resolver(
        FakeHttpResponse(status_code=302, headers={"location": location})
    )
    target = _registered_http_target()

    result = ResolverRegistry([resolver]).resolve_http_store(target)

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.uri == "store://web/nested/artifact.bin"
    assert result.detail == "HTTP artifact fetch failed or was denied."
    assert dns.calls == [("store.example", 443)]
    assert len(client.calls) == 1


def test_http_resolver_reports_drift_on_mismatch():
    resolver, _, _ = _safe_http_resolver(FakeHttpResponse(chunks=(b"actual bytes",)))

    result = resolver.resolve(_http_ref("https://store.example/x", _sha256(b"recorded bytes")))

    assert result.status is ResolutionStatus.DRIFTED
    assert result.observed_hash == _sha256(b"actual bytes")
    assert result.content is None
    assert result.returned_bytes == 0


def test_http_resolver_http_error_status_is_unresolved():
    resolver, _, _ = _safe_http_resolver(FakeHttpResponse(status_code=404))

    result = resolver.resolve(_http_ref("https://store.example/missing", _sha256(b"x")))

    assert result.status is ResolutionStatus.UNRESOLVED
    assert "404" in (result.detail or "")


def test_http_resolver_refuses_oversized_fetch():
    body = b"0123456789" * 10  # 100 bytes
    response = FakeHttpResponse(chunks=(body[:10], body[10:]))
    resolver, _, _ = _safe_http_resolver(
        response,
        max_fetch_bytes=16,
    )

    result = resolver.resolve(_http_ref("https://store.example/big.bin", _sha256(body)))

    assert result.status is ResolutionStatus.UNRESOLVED
    assert "limit" in (result.detail or "").lower()
    assert result.content is None
    assert response.closed is True


def test_http_resolver_rejects_declared_oversize_without_reading_body():
    response = FakeHttpResponse(
        headers={"content-length": "100"},
        chunks=(b"body must not be read",),
    )
    resolver, _, _ = _safe_http_resolver(
        response,
        max_fetch_bytes=16,
    )

    result = resolver.resolve(_http_ref("https://store.example/big.bin", _sha256(b"x")))

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.content is None
    assert response.iterated_chunks == 0
    assert response.closed is True


def test_http_resolver_truncates_payload_but_verifies():
    body = b"abcdefghij"
    resolver, _, _ = _safe_http_resolver(FakeHttpResponse(chunks=(body,)))

    result = resolver.resolve(_http_ref("https://store.example/x", _sha256(body)), max_bytes=4)

    assert result.status is ResolutionStatus.VERIFIED
    assert result.content == b"abcd"
    assert result.truncated is True
    assert result.size_bytes == 10


def test_http_resolver_caps_a_requested_byte_range_but_verifies():
    body = b"0123456789"
    resolver, _, _ = _safe_http_resolver(FakeHttpResponse(chunks=(body[:3], body[3:7], body[7:])))

    result = resolver.resolve(
        _http_ref("https://store.example/x", _sha256(body)),
        max_bytes=2,
        byte_range=(2, 8),
    )

    assert result.status is ResolutionStatus.VERIFIED
    assert result.content == b"23"
    assert result.observed_hash == _sha256(body)
    assert result.size_bytes == len(body)


def test_scoped_http_resolver_caps_a_requested_byte_range_but_verifies():
    body = b"0123456789"
    resolver, _, _ = _safe_http_resolver(FakeHttpResponse(chunks=(body[:3], body[3:7], body[7:])))
    target = _registered_http_target(content_hash=_sha256(body))

    result = resolver.resolve_within_http_store(
        target,
        max_bytes=2,
        byte_range=(2, 8),
    )

    assert result.status is ResolutionStatus.VERIFIED
    assert result.content == b"23"
    assert result.observed_hash == _sha256(body)
    assert result.size_bytes == len(body)
    assert result.uri == target.logical_reference.uri


def test_http_resolver_transport_error_is_unresolved_and_redacted():
    secret = "hunter2"
    resolver, _, _ = _safe_http_resolver(
        OutboundHttpTransportError(
            f"cannot fetch https://user:{secret}@store.example/x?token={secret}"
        )
    )

    result = resolver.resolve(_http_ref("https://store.example/x", _sha256(b"x")))

    assert result.status is ResolutionStatus.UNRESOLVED
    assert "fetch" in (result.detail or "").lower()
    assert secret not in (result.detail or "")
    assert "store.example" not in (result.detail or "")


def test_http_resolver_read_error_is_unresolved_and_closes_response():
    secret = "read-secret"
    response = FakeHttpResponse(
        chunks=(
            b"partial",
            OutboundHttpTransportError(f"socket error at store.example?token={secret}"),
        )
    )
    resolver, _, _ = _safe_http_resolver(response)

    result = resolver.resolve(_http_ref("https://store.example/x", _sha256(b"x")))

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.content is None
    assert secret not in (result.detail or "")
    assert "store.example" not in (result.detail or "")
    assert response.closed is True


def test_http_resolver_credentialed_uri_is_denied_before_open():
    secret = "hunter2"
    resolver, client, dns = _safe_http_resolver()

    result = resolver.resolve(
        _http_ref(
            f"https://user:{secret}@store.example/x",
            _sha256(b"x"),
        )
    )

    assert result.status is ResolutionStatus.UNRESOLVED
    assert secret not in (result.detail or "")
    assert client.calls == []
    assert dns.calls == []
    payload = result.to_json_dict()
    assert payload["uri"] == "http(s)://[redacted]"
    assert secret not in str(payload)


def test_http_resolver_omits_query_credentials_from_verified_display_uri():
    body = b"authorized signed download"
    resolver, _, _ = _safe_http_resolver(FakeHttpResponse(chunks=(body,)))

    result = resolver.resolve(
        _http_ref(
            "https://store.example/x?signature=hunter2#fragment",
            _sha256(body),
        )
    )

    assert result.status is ResolutionStatus.VERIFIED
    assert result.to_json_dict()["uri"] == "https://store.example/x"


def test_http_resolver_denies_unsafe_literal_without_opening_client():
    resolver, client, dns = _safe_http_resolver()

    result = resolver.resolve(
        _http_ref(
            "http://169.254.169.254/latest/meta-data/",
            _sha256(b"x"),
        )
    )

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.content is None
    assert client.calls == []
    assert dns.calls == []


def test_http_resolver_revalidates_and_pins_each_redirect_hop():
    first = FakeHttpResponse(
        status_code=302,
        headers={"location": "https://archive.example/final.bin"},
    )
    body = b"redirected artifact"
    final = FakeHttpResponse(chunks=(body,))
    dns = FakeAddressResolver(
        {
            "store.example": [_PUBLIC_HTTP_IP],
            "archive.example": ["142.250.72.14"],
        }
    )
    clock = FakeClock(100.0)
    resolver, client, _ = _safe_http_resolver(
        first,
        final,
        dns=dns,
        clock=clock,
        deadline_seconds=5.0,
    )

    result = resolver.resolve(_http_ref("https://store.example/start", _sha256(body)))

    assert result.status is ResolutionStatus.VERIFIED
    assert result.content == body
    assert dns.calls == [
        ("store.example", 443),
        ("archive.example", 443),
    ]
    assert [target.hostname for _, target in client.calls] == [
        "store.example",
        "archive.example",
    ]
    assert client.calls[1][1].addresses == (ApprovedSocketAddress.from_ip("142.250.72.14", 443),)
    assert len(dns.deadlines) == 2
    assert len(client.deadlines) == 2
    shared_deadline = dns.deadlines[0]
    assert shared_deadline is not None
    assert shared_deadline.expires_at == 105.0
    assert all(deadline is shared_deadline for deadline in (*dns.deadlines, *client.deadlines))


def test_http_resolver_redirect_chain_expires_before_next_hop() -> None:
    clock = FakeClock()

    def advance_on_location(seconds: float):
        def advance(header_name: str) -> None:
            if header_name.lower() == "location":
                clock.advance(seconds)

        return advance

    first = FakeHttpResponse(
        status_code=302,
        headers={"Location": "https://archive.example/middle"},
        on_get_header=advance_on_location(0.6),
    )
    second = FakeHttpResponse(
        status_code=302,
        headers={"Location": "https://final.example/artifact"},
        on_get_header=advance_on_location(0.5),
    )
    final = FakeHttpResponse(chunks=(b"must not be fetched",))
    dns = FakeAddressResolver(
        {
            "store.example": [_PUBLIC_HTTP_IP],
            "archive.example": ["142.250.72.14"],
            "final.example": ["151.101.1.69"],
        }
    )
    resolver, client, _ = _safe_http_resolver(
        first,
        second,
        final,
        dns=dns,
        clock=clock,
        deadline_seconds=1.0,
    )

    result = resolver.resolve(
        _http_ref("https://store.example/start", _sha256(b"must not be fetched"))
    )

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.content is None
    assert result.observed_hash is None
    assert result.detail == "HTTP artifact fetch failed or was denied."
    assert clock.now == pytest.approx(1.1)
    assert dns.calls == [
        ("store.example", 443),
        ("archive.example", 443),
    ]
    assert [target.hostname for _, target in client.calls] == [
        "store.example",
        "archive.example",
    ]
    assert first.closed is True
    assert second.closed is True
    assert final.closed is False


def test_http_resolver_hashing_expiry_discards_partial_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = b"partially hashed artifact"
    reference = _http_ref("https://store.example/x", _sha256(body))
    clock = FakeClock()
    response = FakeHttpResponse(chunks=(body,))
    resolver, client, dns = _safe_http_resolver(
        response,
        clock=clock,
        deadline_seconds=1.0,
    )
    real_hashlib_new = hashlib.new

    class AdvancingHasher:
        def __init__(self, algorithm: str) -> None:
            self._hasher = real_hashlib_new(algorithm)

        def update(self, chunk: bytes) -> None:
            self._hasher.update(chunk)
            clock.advance(1.0)

        def hexdigest(self) -> str:
            return self._hasher.hexdigest()

    monkeypatch.setattr(
        "lab_tracker.artifact_resolution.hashlib.new",
        AdvancingHasher,
    )

    result = resolver.resolve(reference)

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.content is None
    assert result.observed_hash is None
    assert result.size_bytes is None
    assert response.closed is True
    assert dns.deadlines[0] is client.deadlines[0]


def test_http_resolver_unsafe_redirect_never_reaches_second_target():
    redirect = FakeHttpResponse(
        status_code=302,
        headers={
            "location": "http://169.254.169.254/latest/meta-data/",
        },
    )
    resolver, client, dns = _safe_http_resolver(redirect)

    result = resolver.resolve(_http_ref("https://store.example/start", _sha256(b"x")))

    assert result.status is ResolutionStatus.UNRESOLVED
    assert len(client.calls) == 1
    assert dns.calls == [("store.example", 443)]


@pytest.mark.parametrize(
    "location",
    (
        "http://archive.example/final.bin",
        "https://user:secret@archive.example/final.bin",
    ),
)
def test_http_resolver_rejects_downgrade_and_credentialed_redirects_before_open(
    location: str,
):
    redirect = FakeHttpResponse(
        status_code=302,
        headers={"location": location},
    )
    dns = FakeAddressResolver(
        {
            "store.example": [_PUBLIC_HTTP_IP],
            "archive.example": ["142.250.72.14"],
        }
    )
    resolver, client, _ = _safe_http_resolver(redirect, dns=dns)

    result = resolver.resolve(_http_ref("https://store.example/start", _sha256(b"x")))

    assert result.status is ResolutionStatus.UNRESOLVED
    assert len(client.calls) == 1
    assert dns.calls == [("store.example", 443)]


def test_http_resolver_malformed_redirect_is_redacted_unresolved():
    redirect = FakeHttpResponse(
        status_code=302,
        headers={"location": "http://[::1"},
    )
    resolver, client, dns = _safe_http_resolver(redirect)

    result = resolver.resolve(_http_ref("https://store.example/start", _sha256(b"x")))

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.content is None
    assert result.detail == "HTTP artifact fetch failed or was denied."
    assert redirect.closed is True
    assert len(client.calls) == 1
    assert dns.calls == [("store.example", 443)]


def test_http_resolver_redirect_rebinding_is_denied_before_second_open():
    redirect = FakeHttpResponse(status_code=302, headers={"location": "/next"})
    dns = FakeAddressResolver(
        sequences={
            "store.example": (
                (_PUBLIC_HTTP_IP,),
                ("127.0.0.1",),
            )
        }
    )
    resolver, client, _ = _safe_http_resolver(redirect, dns=dns)

    result = resolver.resolve(_http_ref("https://store.example/start", _sha256(b"x")))

    assert result.status is ResolutionStatus.UNRESOLVED
    assert len(client.calls) == 1
    assert dns.calls == [
        ("store.example", 443),
        ("store.example", 443),
    ]


def test_http_resolver_enforces_finite_redirect_limit():
    resolver, client, _ = _safe_http_resolver(
        FakeHttpResponse(
            status_code=302,
            headers={"location": "https://archive.example/next"},
        ),
        max_redirects=0,
    )

    result = resolver.resolve(_http_ref("https://store.example/start", _sha256(b"x")))

    assert result.status is ResolutionStatus.UNRESOLVED
    assert "redirect" in (result.detail or "").lower()
    assert len(client.calls) == 1


def test_http_resolver_can_resolve_only_http_schemes():
    resolver = HttpResolver()
    assert resolver.can_resolve(_http_ref("https://x/y", _sha256(b"x"))) is True
    assert resolver.can_resolve(_http_ref("http://x/y", _sha256(b"x"))) is True
    assert (
        resolver.can_resolve(
            ExternalArtifactReference(
                source_system="s3", uri="s3://b/k", content_hash=_sha256(b"x")
            )
        )
        is False
    )


def test_http_resolver_treats_malformed_legacy_reference_as_unresolved():
    resolver = HttpResolver()
    ref = _http_ref("https://[::1", _sha256(b"x"))

    assert resolver.can_resolve(ref) is True

    result = resolver.resolve(ref)

    assert result.status is ResolutionStatus.UNRESOLVED
    assert result.content is None
    assert result.to_json_dict()["uri"] == "http(s)://[redacted]"
    assert result.detail == "HTTP artifact fetch failed or was denied."


def test_malformed_legacy_http_uri_is_redacted_despite_mismatched_source_label():
    secret = "hunter2"
    ref = ExternalArtifactReference(
        source_system="anything",
        uri=f"HTTP://user:{secret}@[::1",
        content_hash=_sha256(b"x"),
    )

    result = HttpResolver().resolve(ref)
    payload = result.to_json_dict()

    assert result.status is ResolutionStatus.UNRESOLVED
    assert payload["uri"] == "http(s)://[redacted]"
    assert secret not in str(payload)


def test_default_registry_configures_working_http_resolver():
    body = b"served over http"
    client = FakeSafeHttpClient((FakeHttpResponse(chunks=(body,)),))
    policy = OutboundHttpPolicy(
        address_resolver=FakeAddressResolver({"store.example": [_PUBLIC_HTTP_IP]})
    )
    registry = default_registry(
        http_policy=policy,
        http_client=client,
    )
    resolver = next(
        candidate for candidate in registry._resolvers if isinstance(candidate, HttpResolver)
    )
    result = resolver.resolve(_http_ref("https://store.example/x", _sha256(body)))

    assert result.status is ResolutionStatus.VERIFIED


def test_http_resolver_resolves_explicitly_approved_internal_destination():
    body = b"internal instrument export"
    dns = FakeAddressResolver({"instrument.lab.example": ["10.20.1.7"]})
    policy = OutboundHttpPolicy(
        address_resolver=dns,
        allowed_authorities=("https://instrument.lab.example",),
        allowed_networks=("10.20.0.0/16",),
    )
    client = FakeSafeHttpClient((FakeHttpResponse(chunks=(body,)),))
    resolver = HttpResolver(policy=policy, client=client)

    result = resolver.resolve(
        _http_ref(
            "https://instrument.lab.example/export.bin",
            _sha256(body),
        )
    )

    assert result.status is ResolutionStatus.VERIFIED
    assert result.content == body
    assert client.calls[0][1].addresses == (ApprovedSocketAddress.from_ip("10.20.1.7", 443),)
