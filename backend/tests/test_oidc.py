"""OIDC authentication endpoint tests for Keycloak JWT validation and SAML broker support."""

import pytest

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.oidc import router as oidc_router


def test_oidc_token_validation_no_config_demo_false():
    """PRODUCTION SAFETY: When OIDC_ISSUER not set and allow_demo=false → 400 error.
    
    This enforces that demo mode is explicitly refused in production when
    no Keycloak realm is configured.
    """
    app = FastAPI()
    app.include_router(oidc_router, prefix="/api/v1", tags=["auth"])
    client = TestClient(app)

    # Request without Keycloak config and without allow_demo → should be 400
    resp = client.post(
        "/api/v1/auth/token/validate",
        json={"token": "invalid-token", "allow_demo": False},
    )
    assert resp.status_code == 400, (
        f"Expected 400 when OIDC not configured and allow_demo=false, "
        f"got {resp.status_code}: {resp.json()}"
    )
    detail = resp.json()["detail"]
    assert "Keycloak OIDC not configured" in detail


def test_oidc_token_validation_no_config_demo_true_returns_valid():
    """When OIDC_ISSUER not set and allow_demo=true → demo mode validation returns valid response.
    
    In demo mode, structurally valid JWTs are accepted without signature verification.
    The endpoint should return 200 with valid=True when allow_demo=true and no Keycloak config.
    """
    app = FastAPI()
    app.include_router(oidc_router, prefix="/api/v1", tags=["auth"])
    client = TestClient(app)

    # Use a pre-encoded JWT with no signature verification needed
    # The _validate_demo function checks structural validity with verify_exp/verify_nbf/verify_iat
    # We use a token where iat is in the past and exp is far future
    import jwt
    import time
    
    # Build JWT with future exp and past iat using HS256 with a dummy key
    # The app's _validate_demo uses algorithms=[] and key="", but for testing
    # we just need a token that passes the structural checks
    token = jwt.encode(
        {
            "sub": "test-user",
            "preferred_username": "testuser",
            "email": "test@example.com",
            "exp": 9999999999,   # Far future
            "iat": int(time.time()),  # Current time
        },
        "dummy-key",  # Key unused since algorithms=[] in demo mode
        algorithm="HS256",
    )
    
    resp = client.post(
        "/api/v1/auth/token/validate",
        json={"token": token, "allow_demo": True},
    )
    # Should return 200 with valid=True in demo mode
    assert resp.status_code == 200, (
        f"Expected 200 in demo mode, got {resp.status_code}: {resp.json()}"
    )
    data = resp.json()
    assert data["valid"] is True, f"Expected valid=True, got {data}"
    assert data["sub"] == "test-user"


def test_oidc_config_defaults():
    """Verify OIDC_ISSUER is empty by default (production safety default)."""
    from app.core.config import get_settings
    cfg = get_settings()
    assert cfg.OIDC_ISSUER == "", (
        "OIDC_ISSUER should be empty by default for production safety"
    )


def test_oidclabel_model_requires_https():
    """OIDCLabel issuer validator requires HTTPS in production."""
    from app.api.oidc import OIDCLabel

    # Valid HTTPS issuer should work
    label = OIDCLabel(
        issuer="https://keycloak.example.com/realms/alan-realm",
        client_id="test-client",
        client_secret="test-secret",
        redirect_uri="http://localhost:5173/callback",
    )
    assert label.issuer == "https://keycloak.example.com/realms/alan-realm"

    # HTTP issuer should raise ValueError
    with pytest.raises(ValueError, match="Keycloak issuer URL must use HTTPS"):
        OIDCLabel(
            issuer="http://keycloak.example.com/realms/alan-realm",
            client_id="test-client",
            client_secret="test-secret",
            redirect_uri="http://localhost:5173/callback",
        )


def test_saml_config_model_requires_https():
    """SAMLConfig entity_id validator requires HTTPS in production."""
    from app.api.oidc import SAMLConfig

    # Valid HTTPS entity_id should work
    saml = SAMLConfig(
        entity_id="https://sentinel-station-alan-vo/sp/acs",
        idp_url="https://idp.example.com/sso",
        rp_id="sentinel-station-alan-vo",
        x509_cert="MIIBkjCCAW..."
    )
    assert saml.entity_id == "https://sentinel-station-alan-vo/sp/acs"

    # HTTP entity_id should raise ValueError
    with pytest.raises(ValueError, match="SAML entity ID must use HTTPS"):
        SAMLConfig(
            entity_id="http://saml.example.com/sp/acs",
            idp_url="https://idp.example.com/sso",
            rp_id="sentinel-station-alan-vo",
            x509_cert="MIIBkjCCAW..."
        )
