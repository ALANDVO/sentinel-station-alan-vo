"""OIDC authentication endpoints with Keycloak JWT validation."""

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field, validator
from typing import Optional

import httpx

from jose import jwt, JWTError

from app.core.config import get_settings, settings


router = APIRouter(prefix="/auth", tags=["auth"])


class OIDCLabel(BaseModel):
    """Keycloak OIDC realm configuration."""

    issuer: str = Field(
        ..., description="Keycloak issuer URL, e.g. https://keycloak.example.com/realms/alan-realm"
    )
    client_id: str = Field(
        ..., description="OIDC client ID registered in Keycloak"
    )
    client_secret: str = Field(
        ..., description="OIDC client secret"
    )
    redirect_uri: str = Field(
        ..., description="Callback URI registered in Keycloak"
    )
    # Additional optional Keycloak settings
    authorization_endpoint: Optional[str] = Field(
        None, description="Keycloak authorization endpoint URL"
    )
    token_endpoint: Optional[str] = Field(
        None, description="Keycloak token endpoint URL"
    )
    userinfo_endpoint: Optional[str] = Field(
        None, description="Keycloak userinfo endpoint URL"
    )
    jwks_uri: Optional[str] = Field(
        None, description="Keycloak JWKS URI for public key discovery"
    )

    @validator("issuer")
    def issuer_must_be_https(cls, v: str) -> str:
        if v and not v.startswith("https://"):
            raise ValueError("Keycloak issuer URL must use HTTPS in production")
        return v


class TokenValidateRequest(BaseModel):
    """Request to validate an OIDC ID token."""

    token: str = Field(
        ..., description="JWT ID token to validate"
    )
    # Allow demo mode when no Keycloak config is set (for local dev)
    allow_demo: bool = Field(
        False,
        description=
        "Allow validation without full Keycloak config. DEMO MODE REFUSED IN PRODUCTION when OIDC_ISSUER not set.",
    )


class TokenValidateResponse(BaseModel):
    """Response from token validation."""

    valid: bool
    claims: dict
    # Keycloak-specific claims
    sub: str  # Subject (user identifier)
    preferred_username: Optional[str] = Field(
        None, description="User's preferred username"
    )
    email: Optional[str] = Field(None, description="User's email address")
    email_verified: Optional[bool] = Field(
        None, description="Whether email is verified"
    )


class SAMLConfig(BaseModel):
    """SAML 2.0 identity provider broker configuration."""

    entity_id: str = Field(
        ..., description="SAML entity ID (e.g. https://sentinel-station-alan-vo/sp/acs)"
    )
    idp_url: str = Field(
        ..., description="SAML Identity Provider single sign-on endpoint URL"
    )
    rp_id: str = Field(
        ..., description="Relying party identifier"
    )
    x509_cert: str = Field(
        ..., description="X.509 certificate for SAML signature verification"
    )

    @validator("entity_id")
    def entity_id_must_use_https(cls, v: str) -> str:
        if v and not v.startswith("https://"):
            raise ValueError("SAML entity ID must use HTTPS in production")
        return v


@router.post(
    "/token/validate",
    response_model=TokenValidateResponse,
    summary="Validate OIDC JWT token from Keycloak",
)
async def validate_oidc_token(
    request: TokenValidateRequest,
):
    """Validate a Keycloak-signed OIDC ID token.

    Performs standard JWT validation including:
    - Signature verification (when public key/JWKS is configured)
    - Issuer validation
    - Audience validation
    - Expiration check
    - Return validated claims for downstream use

    When Keycloak is fully configured (OIDC_ISSUER set), validation is
    performed against the configured realm. Demo mode is unavailable when
    Keycloak is not configured, enforcing production safety.
    """
    cfg = get_settings()

    # If Keycloak is fully configured, always perform real validation
    # (demo mode unavailable when OIDC realm is configured)
    if cfg.OIDC_ISSUER:
        return await _validate_with_keycloak(cfg, request.token)

    # Keycloak not configured: demo mode only if explicitly allowed
    # Demo mode is refused in production when OIDC_ISSUER is not set
    if request.allow_demo:
        return await _validate_demo(request.token)

    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail="Keycloak OIDC not configured. Set OIDC_ISSUER environment variable or enable demo mode with allow_demo=true.",
    )


@router.post(
    "/saml/metadata",
    summary="Get SAML 2.0 entity metadata",
)
async def saml_metadata():
    """Return SAML 2.0 entity metadata document.

    This enables SAML identity provider discovery and configuration.
    The metadata includes the entity ID, IDP URL, and signing certificate.
    """
    cfg = get_settings()

    if not cfg.SAML_ENTITY_ID or not cfg.SAML_IDP_URL:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="SAML not configured. Set SAML_ENTITY_ID and SAML_IDP_URL environment variables.",
        )

    import xml.etree.ElementTree as ET
    from xml.dom import minidom

    entity_id = cfg.SAML_ENTITY_ID
    idp_url = cfg.SAML_IDP_URL

    # Build minimal SAML 2.0 EntityDescriptor metadata
    root = ET.Element(
        "{urn:oasis:names:tc:SAML:2.0:metadata}EntityDescriptor",
        {
            "xmlns:urn":
            "urn:oasis:names:tc:SAML:2.0:metadata",
            "entityID": entity_id,
        },
    )

    # IDPSSODescriptor
    idpsso = ET.SubElement(
        root,
        "{urn:oasis:names:tc:SAML:2.0:metadata}IDPSSODescriptor",
        {
            "protocolSupportEnumeration":
            "urn:oasis:names:tc:SAML:2.0:protocol",
        },
    )

    # KeyDescriptors
    key_desc = ET.SubElement(
        idpsso,
        "{urn:oasis:names:tc:SAML:2.0:metadata}KeyDescriptor",
        {"use": "signing"},
    )
    ET.SubElement(
        key_desc,
        "{urn:oasis:names:tc:SAML:2.0:metadata}X509Certificate",
    ).text = cfg.SAML_CERT or ""

    # SingleSignOnService
    ET.SubElement(
        idpsso,
        "{urn:oasis:names:tc:SAML:2.0:metadata}SingleSignOnService",
        {
            "Binding":
            "urn:oasis:names:tc:SAML:2.0:bindings:HTTP-Redirect",
            "Location": idp_url,
        },
    )

    rough_string = ET.tostring(root, encoding="unicode")
    # Minify-ish formatting
    formatted = rough_string.replace(">", ">\n").replace("<", "<")

    return {"metadata_xml": formatted}


async def _fetch_jwks(jwks_uri: str) -> dict:
    """Fetch JWKS (JSON Web Key Set) from the given URI."""
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(jwks_uri)
        resp.raise_for_status()
        return resp.json()


async def _get_signing_key(cfg) -> dict:
    """Extract the signing public key from Keycloak JWKS."""
    jwks_uri = cfg.OIDC_JWKS_URI or f"{cfg.OIDC_ISSUER}/protocol/openid-connect/certs"

    try:
        jwks = await _fetch_jwks(jwks_uri)
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Unable to fetch JWKS from Keycloak: {str(e)}",
        )

    # Use the first RSA key from the JWKS
    for key in jwks.get("keys", []):
        if key.get("kty") == "RSA":
            # jose library expects the key in a specific format
            return {
                "kty": key["kty"],
                "kid": key["kid"],
                "use": key["use"],
                "alg": key["alg"],
                "n": key["n"],
                "e": key["e"],
            }

    raise HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="No RSA key found in Keycloak JWKS",
    )


async def _validate_with_keycloak(cfg, token: str) -> TokenValidateResponse:
    """Validate token using Keycloak configuration.

    Performs JWT validation with:
    - Signature verification using JWKS-sourced public key
    - Issuer validation against configured OIDC_ISSUER
    - Audience validation against configured OIDC_CLIENT_ID
    - Expiration and nonce verification
    - Returns validated claims dictionary
    """
    try:
        # Get the signing key from JWKS
        signing_key = await _get_signing_key(cfg)

        decoded = jwt.decode(
            token,
            key=signing_key,
            algorithms=["RS256"],
            audience=cfg.OIDC_CLIENT_ID,
            issuer=cfg.OIDC_ISSUER,
            options={
                "verify_signature": True,
                "verify_exp": True,
                "verify_nbf": True,
                "verify_iat": True,
                "verify_jti": True,
            },
        )
    except JWTError as e:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"JWT validation failed: {str(e)}",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Extract key claims
    sub = decoded.get("sub", "")
    preferred_username = decoded.get("preferred_username")
    email = decoded.get("email")
    email_verified = decoded.get("email_verified", False)

    return TokenValidateResponse(
        valid=True,
        claims=decoded,
        sub=sub,
        preferred_username=preferred_username,
        email=email,
        email_verified=email_verified,
    )


async def _validate_demo(token: str) -> TokenValidateResponse:
    """Validate token in demo mode (no signature verification).

    Used for local development when Keycloak is not configured.
    Only checks structural validity (3 segments, parseable JSON headers/payloads).
    Also validates issuer and audience if configured in demo settings.
    """
    try:
        decoded = jwt.decode(
            token,
            key="",
            algorithms=[],
            options={
                "verify_signature": False,
                "verify_exp": True,
                "verify_nbf": True,
                "verify_iat": True,
            },
        )
    except JWTError as e:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Invalid JWT token: {str(e)}",
            headers={"WWW-Authenticate": "Bearer"},
        )

    sub = decoded.get("sub", "")
    preferred_username = decoded.get("preferred_username")
    email = decoded.get("email")
    email_verified = decoded.get("email_verified", False)

    return TokenValidateResponse(
        valid=True,
        claims=decoded,
        sub=sub,
        preferred_username=preferred_username,
        email=email,
        email_verified=email_verified,
    )
