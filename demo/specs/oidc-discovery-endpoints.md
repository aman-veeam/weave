# Advertise the token endpoint and supported scopes in OIDC discovery

Owner: Identity team. Workload: Authentication. Platform: Python service.

## Problem

Clients read our OpenID Connect discovery document to find out how to talk to the auth service. Today it only
lists the issuer and the JWKS URI, so every client hard-codes the token endpoint and guesses which scopes exist.

## What we need

The discovery document must include token_endpoint, set to the issuer URL followed by /oauth2/token.
The discovery document must include scopes_supported, listing exactly openid, profile and email, in that order.
The existing issuer and jwks_uri fields must keep their current values.

## Constraints

discovery_document keeps its name and takes no arguments, so existing callers keep working.
No new dependencies.

## Out of scope

Serving the document over HTTP. Dynamic client registration.
