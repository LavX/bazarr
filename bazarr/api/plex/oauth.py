# coding=utf-8

import os
import re
import secrets as _secrets
import time
import uuid
import requests
import xml.etree.ElementTree as ET
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import quote_plus
from flask import request
from flask_restx import Resource, reqparse, abort
import plexapi
from plexapi.exceptions import BadRequest

from . import api_ns_plex
from .exceptions import *  # noqa: F403
from .security import sanitize_log_data, pin_cache, sanitize_server_url


def _generate_state_token() -> str:
    """OAuth CSRF state token. Just a high-entropy random string - the
    encryption-at-rest pipeline owns the apikey/token persistence, but
    the per-PIN state token is purely for protecting the redirect from
    forged requests. Lives in pin_cache only, never on disk."""
    return _secrets.token_urlsafe(32)


def _validate_state_token(state: str, stored_state: str) -> bool:
    if not state or not stored_state:
        return False
    return _secrets.compare_digest(state, stored_state)


from plex.operations import plex_account_verify_ssl  # noqa: E402
from secret_store.scrub import mask_credential_refusal  # noqa: E402
from app.config import settings, write_config  # noqa: E402
from utilities.security_guards import normalized_origin  # noqa: E402
from app.logger import logger  # noqa: E402
from utilities.plex_utils import _get_library_locations  # noqa: E402
from ..utils import authenticate  # noqa: E402


def _update_plexapi_headers():
    """Update plexapi headers to show Bazarr identity in Plex.

    Sets product name, version, instance name, and client ID for consistent
    device identification across all Plex API calls via plexapi library.
    """
    bazarr_version = os.environ.get("BAZARR_VERSION", "unknown")
    instance_name = settings.general.get("instance_name", "Bazarr")
    client_id = get_or_create_client_identifier()

    plexapi.BASE_HEADERS["X-Plex-Product"] = "Bazarr"
    plexapi.BASE_HEADERS["X-Plex-Version"] = bazarr_version
    plexapi.BASE_HEADERS["X-Plex-Device-Name"] = instance_name
    plexapi.BASE_HEADERS["X-Plex-Client-Identifier"] = client_id


# Pre-secret_store, Plex used a per-namespace TokenManager backed by
# plex.encryption_key. encrypt_token / decrypt_token are kept as
# compatibility shims that pass the credential through unchanged - the
# secret_store at-rest pipeline owns encryption now, and the in-memory
# values are already plaintext by the time these helpers see them.
def encrypt_token(token):
    return token if token else None


def decrypt_token(encrypted_token):
    if not encrypted_token:
        return None
    # The unified pipeline decrypts on boot; what we have here IS the
    # plaintext. Returning it unchanged is correct.
    return encrypted_token


def sync_plex_account(**kwargs):
    """Carry an account change onto the Plex destination row.

    Imported lazily so this module keeps loading when the destination layer is
    unavailable, which is the same reason its own failures are swallowed.
    """
    from media_servers.plex_account import sync_plex_account as sync

    return sync(**kwargs)


def generate_client_id():
    return str(uuid.uuid4())


def get_or_create_client_identifier():
    """Get existing client identifier or create and persist a new one.

    This ensures each Bazarr instance has a persistent, unique identifier
    that survives restarts and is used consistently in all Plex API calls.
    """
    client_id = settings.plex.get("client_identifier", "")
    if not client_id:
        client_id = str(uuid.uuid4())
        settings.plex.client_identifier = client_id
        write_config()
        logger.info(
            f"Generated new persistent Plex client identifier: {client_id[:8]}..."
        )
    return client_id


def get_decrypted_token():
    auth_method = settings.plex.get("auth_method", "apikey")

    if auth_method == "oauth":
        token = settings.plex.get("token")
        return token if token else None
    apikey = settings.plex.get("apikey")
    return apikey if apikey else None


def _plex_pass_required(feature_name):
    return (
        f'Plex Pass subscription required. The "{feature_name}" feature requires Plex Pass. '
        "Please subscribe at https://www.plex.tv/plans/"
    )


def _plex_sign_in_required(message):
    """The answer when Bazarr holds no Plex token for what was asked.

    A 409 rather than a 401: the web client reads any 401 as its own Bazarr
    session ending and goes back to the login page, when only Plex is signed
    out. The Plex panel reads the code and asks for a Plex sign-in instead.
    """
    return {"error": message, "error_code": "sign_in_required"}, 409


def _refused_plex_pass(error):
    """Whether plex.tv refused a Plex Pass endpoint to this account.

    plexapi raises BadRequest for every status but 404, or its Unauthorized
    subclass for a 401 and an invalid-token 422, with the status first in its
    message and the response body after it. plex.tv answers 403 with code 1043
    when the account has no Plex Pass, which is an answer to show, not a
    failure. A 403 for any other reason is a failure.
    """
    message = str(error)
    return (
        isinstance(error, BadRequest)
        and message.startswith("(403)")
        and re.search(r"\bcode\W{1,3}1043\b", message) is not None
    )


def check_plex_pass_feature(account, feature_name):
    """
    Check if a Plex account has access to a specific Plex Pass feature.

    This helper function can be reused across the codebase to check for
    any Plex Pass feature (webhooks, sync, hardware_transcoding, etc.)

    Args:
        account: MyPlexAccount instance
        feature_name: The feature to check (e.g., 'webhooks', 'sync')

    Returns:
        tuple: (has_feature: bool, error_message: str or None)
               - (True, None) if feature is available
               - (False, error_message) if feature is not available
    """
    # Check if subscription is active first
    if not account.subscriptionActive:
        return False, _plex_pass_required(feature_name)

    # Check if specific feature is in the subscription features list
    if feature_name not in account.subscriptionFeatures:
        return False, (
            f'The "{feature_name}" feature is not available for your Plex account. '
            "This may require a different Plex Pass tier or the feature may be disabled."
        )

    return True, None


def validate_plex_token(token):
    if not token:
        raise InvalidTokenError(  # noqa: F405
            "No authentication token provided. Please authenticate with Plex first."
        )

    try:
        headers = {"X-Plex-Token": token, "Accept": "application/json"}
        response = requests.get(
            "https://plex.tv/api/v2/user",
            headers=headers,
            timeout=10,
            allow_redirects=False,
        )
        if response.status_code == 401:
            raise InvalidTokenError(  # noqa: F405
                "Plex server rejected the authentication token. Token may be invalid or expired."
            )
        elif response.status_code == 403:
            raise UnauthorizedError(  # noqa: F405
                "Access forbidden. Your Plex account may not have sufficient permissions."
            )
        elif response.status_code == 404:
            raise PlexConnectionError(  # noqa: F405
                "Plex user API endpoint not found. Please check your Plex server version."
            )
        response.raise_for_status()
        return response.json()
    except requests.exceptions.ConnectionError as e:
        logger.error(f"Connection to Plex.tv failed: {str(e)}")
        raise PlexConnectionError(  # noqa: F405
            "Unable to connect to Plex.tv servers. Please check your internet connection."
        )
    except requests.exceptions.Timeout as e:
        logger.error(f"Plex.tv request timed out: {str(e)}")
        raise PlexConnectionError(  # noqa: F405
            "Request to Plex.tv timed out. Please try again later."
        )
    except requests.exceptions.RequestException as e:
        logger.error(f"Plex token validation failed: {type(e).__name__}: {str(e)}")
        raise PlexConnectionError(f"Failed to validate token with Plex.tv: {str(e)}")  # noqa: F405


def refresh_token(token):
    if not token:
        raise InvalidTokenError("No authentication token provided for refresh.")  # noqa: F405

    try:
        headers = {"X-Plex-Token": token, "Accept": "application/json"}

        response = requests.get(
            "https://plex.tv/api/v2/ping",
            headers=headers,
            timeout=10,
            allow_redirects=False,
        )

        if response.status_code == 401:
            raise TokenExpiredError(  # noqa: F405
                "Plex authentication token has expired and cannot be refreshed."
            )
        elif response.status_code == 403:
            raise UnauthorizedError(  # noqa: F405
                "Access forbidden during token refresh. Your Plex account may not have sufficient permissions."
            )

        response.raise_for_status()
        return token

    except requests.exceptions.ConnectionError as e:
        logger.error(f"Connection to Plex.tv failed during token refresh: {str(e)}")
        raise PlexConnectionError(  # noqa: F405
            "Unable to connect to Plex.tv servers for token refresh. Please check your internet connection."
        )
    except requests.exceptions.Timeout as e:
        logger.error(f"Plex.tv token refresh timed out: {str(e)}")
        raise PlexConnectionError(  # noqa: F405
            "Token refresh request to Plex.tv timed out. Please try again later."
        )
    except requests.exceptions.RequestException as e:
        logger.error(f"Plex token refresh failed: {type(e).__name__}: {str(e)}")
        raise PlexConnectionError(f"Failed to refresh token with Plex.tv: {str(e)}")  # noqa: F405


def test_plex_connection(uri, token, verify):
    if not uri or not token:
        return False, None

    try:
        uri = sanitize_server_url(uri)

        headers = {"X-Plex-Token": token, "Accept": "application/json"}

        start_time = time.time()
        # The token never follows a redirect: a server that answers with one
        # is not the server this address was verified for.
        response = requests.get(
            f"{uri}/identity",
            headers=headers,
            timeout=3,
            verify=verify,
            allow_redirects=False,
        )
        latency_ms = int((time.time() - start_time) * 1000)

        if response.status_code == 200:
            return True, latency_ms
        else:
            return False, None
    except Exception as e:
        logger.debug(
            f"Plex connection test failed for {sanitize_log_data(uri)}: {type(e).__name__}"
        )
        return False, None


@api_ns_plex.route("plex/oauth/pin")
class PlexPin(Resource):
    post_request_parser = reqparse.RequestParser()
    post_request_parser.add_argument(
        "clientId", type=str, required=False, help="Client ID"
    )

    @authenticate
    @api_ns_plex.doc(parser=post_request_parser)
    def post(self):
        try:
            args = self.post_request_parser.parse_args()  # noqa: F841

            # Use persistent client identifier for consistent device identity
            client_id = get_or_create_client_identifier()

            # Get instance name and version for device identification in Plex
            instance_name = settings.general.get("instance_name", "Bazarr")
            bazarr_version = os.environ.get("BAZARR_VERSION", "unknown")

            state_token = _generate_state_token()

            headers = {
                "Accept": "application/json",
                "Content-Type": "application/json",
                "X-Plex-Product": "Bazarr",
                "X-Plex-Version": bazarr_version,
                "X-Plex-Client-Identifier": client_id,
                "X-Plex-Platform": "Web",
                "X-Plex-Platform-Version": "1.0",
                "X-Plex-Device": "Bazarr",
                "X-Plex-Device-Name": instance_name,
            }

            response = requests.post(
                "https://plex.tv/api/v2/pins",
                headers=headers,
                json={"strong": True},
                timeout=10,
            )
            response.raise_for_status()

            pin_data = response.json()

            pin_cache.set(
                str(pin_data["id"]),
                {
                    "code": pin_data["code"],
                    "client_id": client_id,
                    "state_token": state_token,
                    "created_at": datetime.now().isoformat(),
                },
            )

            # Include instance name in auth URL for Plex device display
            instance_name_encoded = quote_plus(instance_name)

            return {
                "data": {
                    "pinId": pin_data["id"],
                    "code": pin_data["code"],
                    "clientId": client_id,
                    "state": state_token,
                    "authUrl": f"https://app.plex.tv/auth#?clientID={client_id}&code={pin_data['code']}&context[device][product]=Bazarr&context[device][deviceName]={instance_name_encoded}",
                }
            }

        except requests.exceptions.RequestException as e:
            logger.error(f"Failed to create PIN: {type(e).__name__}")
            return {
                "error": f"Failed to create PIN: {str(e)}",
                "code": "PLEX_CONNECTION_ERROR",
            }, 503

    @authenticate
    def get(self):
        abort(405, "Method not allowed. Use POST.")


@api_ns_plex.route("plex/oauth/pin/<string:pin_id>/check")
class PlexPinCheck(Resource):
    @authenticate
    def get(self, pin_id):
        try:
            state_param = request.args.get("state")

            cached_pin = pin_cache.get(pin_id)
            if not cached_pin:
                raise PlexPinExpiredError("PIN not found or expired")  # noqa: F405

            stored_state = cached_pin.get("state_token")
            if stored_state:
                if not state_param or not _validate_state_token(
                    state_param, stored_state
                ):
                    logger.warning(f"CSRF state validation failed for PIN {pin_id}")
                    abort(403, "Request validation failed")

            headers = {
                "Accept": "application/json",
                "X-Plex-Client-Identifier": cached_pin["client_id"],
            }

            response = requests.get(
                f"https://plex.tv/api/v2/pins/{pin_id}", headers=headers, timeout=10
            )

            if response.status_code == 404:
                pin_cache.delete(pin_id)
                raise PlexPinExpiredError("PIN expired or consumed")  # noqa: F405

            response.raise_for_status()
            pin_data = response.json()

            if pin_data.get("authToken"):
                user_data = validate_plex_token(pin_data["authToken"])

                encrypted_token = encrypt_token(pin_data["authToken"])

                user_id = user_data.get("id")
                user_id_str = str(user_id) if user_id is not None else ""

                # An account transition: every write to the account's own
                # settings runs under the account lock, so a verification whose
                # plex.tv answer is still in flight can neither read half of
                # one nor write over one.
                from media_servers.plex_account import ACCOUNT_LOCK

                with ACCOUNT_LOCK:
                    settings.plex.apikey = ""
                    settings.plex.ip = "127.0.0.1"
                    settings.plex.port = 32400
                    settings.plex.ssl = False

                    settings.plex.token = encrypted_token
                    settings.plex.username = user_data.get("username") or ""
                    settings.plex.email = user_data.get("email") or ""
                    settings.plex.user_id = user_id_str
                    settings.plex.auth_method = "oauth"
                    settings.general.use_plex = True

                    # Signing in replaces the account's credentials, exactly as
                    # signing out clears them: end the decrypt failures of the
                    # paths this branch sets before the write, or the health
                    # issue would keep asking for an API key the user has
                    # replaced, and the preserve pass would keep the old token's
                    # recoverable ciphertext over the fresh one.
                    from secret_store.migration import clear_decrypt_failure_path

                    for path in (
                        "plex.token",
                        "plex.apikey",
                        "plex.username",
                        "plex.email",
                    ):
                        clear_decrypt_failure_path(path)

                    try:
                        write_config()
                        # The account now holds the credential the refresh worker
                        # needs, so its destination row has to hold it too, and a
                        # completed sign-in switches it back on after a sign-out.
                        sync_plex_account(signed_in=True)
                        pin_cache.delete(pin_id)

                        logger.info(
                            f"OAuth authentication successful for user: {sanitize_log_data(user_data.get('username', ''))}"
                        )

                        return {
                            "data": {
                                "authenticated": True,
                                "username": user_data.get("username"),
                                "email": user_data.get("email"),
                            }
                        }
                    except Exception as config_error:
                        logger.error(f"Failed to save OAuth settings: {config_error}")

                        settings.plex.token = ""
                        settings.plex.username = ""
                        settings.plex.email = ""
                        settings.plex.user_id = ""
                        settings.plex.auth_method = "apikey"

                        return {
                            "error": "Failed to save authentication settings",
                            "code": "CONFIG_SAVE_ERROR",
                        }, 500

            return {"data": {"authenticated": False, "code": pin_data.get("code")}}

        except PlexAuthError as e:  # noqa: F405
            return {
                "error": e.message,
                "code": e.error_code,
            }, e.status_code

        except requests.exceptions.RequestException as e:
            logger.error(f"Failed to check PIN: {type(e).__name__}")
            return {
                "error": f"Failed to check PIN: {str(e)}",
                "code": "PLEX_CONNECTION_ERROR",
            }, 503


@api_ns_plex.route("plex/oauth/validate")
class PlexValidate(Resource):
    @authenticate
    def get(self):
        try:
            auth_method = settings.plex.get("auth_method", "apikey")
            decrypted_token = get_decrypted_token()

            if not decrypted_token:
                return {"data": {"valid": False, "auth_method": auth_method}}, 200

            user_data = validate_plex_token(decrypted_token)

            return {
                "data": {
                    "valid": True,
                    "username": user_data.get("username"),
                    "email": user_data.get("email"),
                    "auth_method": auth_method,
                }
            }
        except PlexAuthError as e:  # noqa: F405
            return {
                "data": {"valid": False, "error": e.message, "code": e.error_code}
            }, 200


@api_ns_plex.route("plex/oauth/servers")
class PlexServers(Resource):
    @authenticate
    def get(self):
        try:
            decrypted_token = get_decrypted_token()
            if not decrypted_token:
                return {"data": []}

            headers = {"X-Plex-Token": decrypted_token, "Accept": "application/json"}

            response = requests.get(
                "https://plex.tv/pms/resources",
                headers=headers,
                params={"includeHttps": "1", "includeRelay": "1"},
                timeout=10,
                allow_redirects=False,
            )

            if response.status_code in (401, 403):
                logger.warning(f"Plex authentication failed: {response.status_code}")
                return {"data": []}
            elif response.status_code != 200:
                logger.error(f"Plex API error: {response.status_code}")
                raise PlexConnectionError(  # noqa: F405
                    f"Failed to get servers: HTTP {response.status_code}"
                )

            response.raise_for_status()

            content_type = response.headers.get("content-type", "")
            if "application/json" in content_type:
                resources_data = response.json()
            elif "application/xml" in content_type or "text/xml" in content_type:
                root = ET.fromstring(response.text)
                resources_data = []
                for device in root.findall("Device"):
                    connections = []
                    for conn in device.findall("Connection"):
                        connections.append(  # noqa: PERF401
                            {
                                "uri": conn.get("uri"),
                                "protocol": conn.get("protocol"),
                                "address": conn.get("address"),
                                "port": int(conn.get("port", 0)),
                                "local": conn.get("local") == "1",
                            }
                        )

                    if (
                        device.get("provides") == "server"
                        and device.get("owned") == "1"
                    ):
                        resources_data.append(
                            {
                                "name": device.get("name"),
                                "clientIdentifier": device.get("clientIdentifier"),
                                "provides": device.get("provides"),
                                "owned": device.get("owned") == "1",
                                "connections": connections,
                                "productVersion": device.get("productVersion"),
                                "platform": device.get("platform"),
                                "device": device.get("device"),
                            }
                        )
            else:
                raise PlexConnectionError(f"Unexpected response format: {content_type}")  # noqa: F405

            # Read once here rather than in the worker threads below, which
            # would each open a database session of their own.
            verify = plex_account_verify_ssl()
            servers = []
            for device in resources_data:
                if (
                    isinstance(device, dict)
                    and device.get("provides") == "server"
                    and device.get("owned")
                ):
                    # Collect all connections for parallel testing
                    connection_candidates = []
                    connections = []
                    for conn in device.get("connections", []):
                        connection_data = {
                            "uri": conn["uri"],
                            "protocol": conn.get("protocol"),
                            "address": conn.get("address"),
                            "port": conn.get("port"),
                            "local": conn.get("local", False),
                        }
                        connection_candidates.append(connection_data)

                    # Test all connections in parallel using threads
                    if connection_candidates:

                        def test_connection_wrapper(conn_data):
                            available, latency = test_plex_connection(
                                conn_data["uri"], decrypted_token, verify
                            )
                            if available:
                                conn_data["available"] = True
                                conn_data["latency"] = latency
                                return conn_data
                            return None

                        # Test connections in parallel with max 5 threads
                        with ThreadPoolExecutor(
                            max_workers=min(5, len(connection_candidates))
                        ) as executor:
                            future_to_conn = {
                                executor.submit(test_connection_wrapper, conn): conn
                                for conn in connection_candidates
                            }

                            for future in as_completed(future_to_conn, timeout=10):
                                try:
                                    result = future.result()
                                    if result:
                                        connections.append(result)
                                except Exception as e:
                                    logger.debug(f"Connection test failed: {e}")

                    if connections:
                        # Sort connections by latency to find the best one
                        connections.sort(key=lambda x: x.get("latency", float("inf")))
                        bestConnection = connections[0] if connections else None

                        server_data = {
                            "name": device["name"],
                            "machineIdentifier": device["clientIdentifier"],
                            "connections": connections,
                            "bestConnection": bestConnection,
                            "version": device.get("productVersion"),
                            "platform": device.get("platform"),
                            "device": device.get("device"),
                        }
                        servers.append(server_data)

            return {"data": servers}

        except requests.exceptions.RequestException as e:
            logger.warning(f"Failed to connect to Plex: {type(e).__name__}: {str(e)}")
            return {"data": []}
        except Exception as e:
            logger.warning(
                f"Unexpected error getting Plex servers: {type(e).__name__}: {str(e)}"
            )
            return {"data": []}


@api_ns_plex.route("plex/oauth/libraries")
class PlexLibraries(Resource):
    @authenticate
    def get(self):
        try:
            decrypted_token = get_decrypted_token()
            if not decrypted_token:
                logger.debug("No decrypted token available for Plex library fetching")
                return {"data": []}

            # No stored address is trusted on its word: the stored selection is
            # kept only while plex.tv lists it for the signed-in account, and
            # while plex.tv cannot be reached the token goes nowhere. The check
            # is remembered per credential, so it costs one plex.tv call per
            # start; an address plex.tv does not list is dropped and the card
            # asks the user to choose the server again. The credential the
            # listing was verified with is the one every send below carries, so
            # a sign-in landing between the verification and the sends cannot
            # put a stale one on a freshly verified address.
            # The credential, the destination and the TLS choice are one
            # coherent capture: the credential and the choice are read
            # together under the account lock, the one every account save
            # holds, and the destination is the listing the plex.tv ask
            # captures for that same credential and confirms under the same
            # lock, so a selection the verification prunes or rewrites moves
            # only through it. The ask runs outside the lock, and the captured
            # credential and choice are confirmed before any send, so an
            # account transition landing between the capture and the send can
            # neither carry its replacement token under the weaker choice the
            # capture read nor send the captured token once the account left it
            # behind.
            from media_servers.plex_account import (
                ACCOUNT_LOCK,
                account_credential,
                verified_server_addresses,
            )

            with ACCOUNT_LOCK:
                verify = plex_account_verify_ssl()
                captured_token = account_credential(settings.plex)
            server_connections, status, verified_token = verified_server_addresses(
                settings, persist=write_config
            )
            if status == "sign-in":
                logger.debug(
                    "Plex rejected the stored token while listing libraries; sign in again"
                )
                return {"data": []}
            if status == "unreachable" or not server_connections:
                if settings.plex.get("server_url"):
                    # A selection exists but cannot be verified right now: say
                    # so once, rather than warning on every call for an
                    # account that has not picked a server at all.
                    logger.warning(
                        "BAZARR could not verify the stored Plex server address; "
                        "no token is sent until Plex lists it"
                    )
                return {"data": []}
            if not verified_token or not verified_token.strip():
                return {"data": []}
            with ACCOUNT_LOCK:
                # The captured account, confirmed against what is stored now:
                # a credential or a choice that moved while plex.tv was being
                # asked is re-read on the next call instead of being sent
                # what an older account was captured with.
                if (
                    account_credential(settings.plex) != captured_token
                    or plex_account_verify_ssl() != verify
                ):
                    logger.debug(
                        "The Plex account changed while its libraries were being "
                        "listed; no token was sent"
                    )
                    return {"data": []}

            logger.debug(
                f"Fetching Plex libraries for server: {settings.plex.get('server_name', 'Unknown')}"
            )

            headers = {"X-Plex-Token": verified_token, "Accept": "application/json"}

            # Try each connection in order until one succeeds (round-robin)
            sections = []
            successful_server_url = None

            for idx, server_url in enumerate(server_connections, 1):
                try:
                    logger.debug(
                        f"Attempting to fetch libraries from connection {idx}/{len(server_connections)}: {sanitize_server_url(server_url)}"
                    )

                    # Get libraries from this server URL. The token never
                    # follows a redirect: a server that answers with one is not
                    # the server this address was verified for.
                    lib_response = requests.get(
                        f"{server_url}/library/sections",
                        headers=headers,
                        timeout=10,
                        verify=verify,
                        allow_redirects=False,
                    )

                    if lib_response.status_code in (401, 403):
                        logger.debug(
                            f"Connection {idx}: Authentication failed ({lib_response.status_code})"
                        )
                        continue
                    elif lib_response.status_code != 200:
                        logger.debug(
                            f"Connection {idx}: HTTP {lib_response.status_code}"
                        )
                        continue

                    # Parse the response
                    lib_content_type = lib_response.headers.get("content-type", "")

                    if "application/json" in lib_content_type:
                        data = lib_response.json()
                        if (
                            "MediaContainer" in data
                            and "Directory" in data["MediaContainer"]
                        ):
                            sections = data["MediaContainer"]["Directory"]
                    elif (
                        "application/xml" in lib_content_type
                        or "text/xml" in lib_content_type
                    ):
                        import xml.etree.ElementTree as ET

                        root = ET.fromstring(lib_response.text)
                        sections = []
                        for directory in root.findall("Directory"):
                            sections.append(
                                {
                                    "key": directory.get("key"),
                                    "title": directory.get("title"),
                                    "type": directory.get("type"),
                                    "count": int(directory.get("count", 0)),
                                    "agent": directory.get("agent", ""),
                                    "scanner": directory.get("scanner", ""),
                                    "language": directory.get("language", ""),
                                    "uuid": directory.get("uuid", ""),
                                    "updatedAt": int(directory.get("updatedAt", 0)),
                                    "createdAt": int(directory.get("createdAt", 0)),
                                }
                            )

                    # If we got sections, this connection worked
                    if sections:
                        successful_server_url = server_url
                        logger.debug(
                            f"Successfully fetched libraries from connection {idx}/{len(server_connections)}"
                        )
                        break
                    else:
                        logger.debug(f"Connection {idx}: No sections returned")

                except requests.exceptions.RequestException as e:
                    logger.debug(
                        f"Connection {idx} failed: {type(e).__name__}: {str(e)}"
                    )
                    continue
                except Exception as e:
                    logger.debug(
                        f"Connection {idx} error: {type(e).__name__}: {str(e)}"
                    )
                    continue

            # If no connection succeeded, return empty
            if not successful_server_url or not sections:
                logger.warning(
                    f"Failed to fetch libraries from all {len(server_connections)} connection(s)"
                )
                return {"data": []}

            # Filter and format libraries for movie and show types only
            libraries = []
            for section in sections:
                if isinstance(section, dict) and section.get("type") in [
                    "movie",
                    "show",
                ]:
                    # Get the actual count of items in this library section
                    try:
                        section_key = section.get("key")
                        count_response = requests.get(
                            f"{successful_server_url}/library/sections/{section_key}/all",
                            headers={
                                "X-Plex-Token": verified_token,
                                "Accept": "application/json",
                            },
                            timeout=5,
                            verify=verify,
                            allow_redirects=False,
                        )

                        actual_count = 0
                        if count_response.status_code == 200:
                            count_data = count_response.json()
                            if "MediaContainer" in count_data:
                                container = count_data["MediaContainer"]
                                # The 'size' field contains the number of items in the library
                                actual_count = int(
                                    container.get(
                                        "size", len(container.get("Metadata", []))
                                    )
                                )

                        logger.debug(
                            f"Library '{section.get('title')}' has {actual_count} items"
                        )

                    except Exception as e:
                        logger.warning(
                            f"Failed to get count for library {section.get('title')}: {e}"
                        )
                        actual_count = 0

                    libraries.append(
                        {
                            "key": str(section.get("key", "")),
                            "title": section.get("title", ""),
                            "type": section.get("type", ""),
                            "count": actual_count,
                            "agent": section.get("agent", ""),
                            "scanner": section.get("scanner", ""),
                            "language": section.get("language", ""),
                            "uuid": section.get("uuid", ""),
                            "updatedAt": int(section.get("updatedAt", 0)),
                            "createdAt": int(section.get("createdAt", 0)),
                            "locations": _get_library_locations(
                                successful_server_url,
                                section_key,
                                verified_token,
                                verify,
                            ),
                        }
                    )

            logger.debug(
                f"Successfully retrieved {len(libraries)} movie/show libraries from Plex"
            )
            return {"data": libraries}

        except requests.exceptions.RequestException as e:
            logger.warning(
                f"Failed to connect to Plex server: {type(e).__name__}: {str(e)}"
            )
            return {"data": []}
        except Exception as e:
            logger.warning(
                f"Unexpected error getting Plex libraries: {type(e).__name__}: {str(e)}"
            )
            return {"data": []}


@api_ns_plex.route("plex/oauth/logout")
class PlexLogout(Resource):
    post_request_parser = reqparse.RequestParser()

    @authenticate
    @api_ns_plex.doc(parser=post_request_parser)
    def post(self):
        try:
            # An account transition, under the account lock like every other.
            from media_servers.plex_account import ACCOUNT_LOCK

            with ACCOUNT_LOCK:
                settings.plex.token = ""
                settings.plex.apikey = ""
                settings.plex.apikey_encrypted = False
                settings.plex.ip = "127.0.0.1"
                settings.plex.port = 32400
                settings.plex.ssl = False
                settings.plex.username = ""
                settings.plex.email = ""
                settings.plex.user_id = ""
                settings.plex.auth_method = "apikey"
                settings.plex.server_machine_id = ""
                settings.plex.server_name = ""
                settings.plex.server_url = ""
                settings.plex.server_local = False
                settings.plex.encryption_key = ""
                settings.general.use_plex = False

                # Signing out is a purposeful clear of the account credentials.
                # End any decrypt failure they carry before the write, or the
                # preserve pass would keep the recoverable ciphertext on disk
                # and the health issue would keep asking for an account the
                # user just signed out of (and the old token would return with
                # the right master key after a restart).
                from secret_store.migration import clear_decrypt_failure_path

                for path in (
                    "plex.token",
                    "plex.apikey",
                    "plex.username",
                    "plex.email",
                ):
                    clear_decrypt_failure_path(path)

                write_config()
                # Switched off and stripped of its credential, not deleted: signing
                # back in keeps the libraries and toggles the user chose.
                sync_plex_account(signed_out=True)

            return {"success": True}
        except Exception as e:
            logger.error(f"Logout failed: {e}")
            return {"error": "Failed to logout"}, 500


@api_ns_plex.route("plex/encrypt-apikey")
class PlexEncryptApiKey(Resource):
    post_request_parser = reqparse.RequestParser()

    @authenticate
    @api_ns_plex.doc(parser=post_request_parser)
    def post(self):
        # Encryption is now automatic at write time via secret_store, so
        # this endpoint is a no-op. Kept for any frontend code that still
        # POSTs here on save - returning success preserves the old
        # protocol without touching the credential.
        return {"success": True, "message": "API key encryption is automatic now"}


@api_ns_plex.route("plex/apikey")
class PlexApiKey(Resource):
    post_request_parser = reqparse.RequestParser()
    post_request_parser.add_argument("apikey", type=str, required=True, help="API key")

    @authenticate
    @api_ns_plex.doc(parser=post_request_parser)
    def post(self):
        try:
            args = self.post_request_parser.parse_args()
            apikey = args.get("apikey", "").strip()

            if not apikey:
                return {"error": "API key is required"}, 400

            refusal = mask_credential_refusal("plex.apikey", apikey)
            if refusal:
                return {"error": refusal}, 400

            # An account transition, under the account lock like every other.
            from media_servers.plex_account import ACCOUNT_LOCK

            with ACCOUNT_LOCK:
                # Plaintext into in-memory settings; secret_store encrypts on
                # write_config(). The legacy apikey_encrypted=True flag is no
                # longer needed - leave it cleared so the legacy migration
                # path doesn't get re-triggered on reboot.
                settings.plex.apikey = apikey
                settings.plex.apikey_encrypted = False
                settings.plex.auth_method = "apikey"
                # Signing out switched Plex off. Typing in a key is the user asking
                # for it back, so the master switch goes with the destination.
                settings.general.use_plex = True

                write_config()
                # Typing in a key is the same explicit "use Plex" as signing in.
                sync_plex_account(signed_in=True)

            logger.debug("API key saved")
            return {"success": True, "message": "API key saved securely"}

        except Exception as e:
            logger.error(f"Failed to save API key: {e}")
            return {"error": "Failed to save API key"}, 500


@api_ns_plex.route("plex/test-connection")
class PlexTestConnection(Resource):
    post_request_parser = reqparse.RequestParser()
    post_request_parser.add_argument("uri", type=str, required=True, help="Server URI")

    @authenticate
    @api_ns_plex.doc(parser=post_request_parser)
    def post(self):
        args = self.post_request_parser.parse_args()
        uri = args.get("uri")

        # Token-exfiltration guard: the credential is sent only to a stored
        # origin, compared on scheme, host and port. Under the sign-in method
        # that origin is a verified stored server address, one plex.tv lists
        # for the account, and what the credential is sent to is the URI
        # plex.tv listed for it, never the string the request typed or the
        # string stored, since a parser can read either two ways. Under the
        # API key method it is the origin the host, port and TLS settings
        # build. The credential the listing was verified with is the one the
        # request below sends.

        # The guard's own reads, the API key snapshot included, are part of the
        # test: a read that raises, such as the account's instance lookup
        # hitting a database error, is answered as the route's own failure
        # rather than escaping its handler.
        try:
            # The credential, the destination and the TLS choice are one
            # coherent capture: the credential and the choice are read together
            # under the account lock, the one every account save holds, and the
            # destination is the listing the plex.tv verification captures for
            # that same credential and confirms under the same lock, so a
            # selection the verification prunes or rewrites moves only through
            # it. The verification runs outside the lock, and the captured
            # credential and choice are confirmed before the send, so an
            # account transition landing between the capture and the send can
            # neither carry its replacement token under the weaker choice the
            # capture read nor send the captured token once the account left it
            # behind. The API key method takes its own snapshot below, under the
            # same lock.
            from media_servers.plex_account import ACCOUNT_LOCK, account_credential

            with ACCOUNT_LOCK:
                account_verify = plex_account_verify_ssl()
                captured_token = account_credential(settings.plex)
            if settings.plex.get("auth_method", "apikey") == "oauth":
                if not get_decrypted_token():
                    return _plex_sign_in_required(
                        "Sign in to Plex to test the connection."
                    )
                from media_servers.plex_account import verified_server_addresses

                addresses, status, verified_token = verified_server_addresses(
                    settings, persist=write_config
                )
                if status == "sign-in":
                    return _plex_sign_in_required(
                        "Sign in to Plex again to test the connection."
                    )
                if status == "unreachable":
                    return {
                        "success": False,
                        "error": "Plex could not be reached to verify the server address",
                    }, 400
                if not addresses:
                    return {
                        "success": False,
                        "error": "Plex does not list a server address for the signed-in account; "
                        "choose the server again",
                    }, 400
                listed = {normalized_origin(address): address for address in addresses}
                origin = normalized_origin(uri)
                if origin is None or origin not in listed:
                    return {
                        "success": False,
                        "error": "Refusing to send Plex credentials to an untrusted host",
                    }, 400
                uri = listed[origin]
                with ACCOUNT_LOCK:
                    # The captured account, confirmed against what is stored
                    # now: a credential or a choice that moved while plex.tv
                    # was being asked makes the test fail rather than send
                    # what an older account was captured with.
                    if (
                        account_credential(settings.plex) != captured_token
                        or plex_account_verify_ssl() != account_verify
                    ):
                        return {
                            "success": False,
                            "error": "The Plex account changed while the connection was "
                            "being tested. Test it again.",
                        }, 400
            else:
                # The trusted origin is the configured address itself, normalized
                # the same way the submitted one is, so the two sides agree on
                # every spelling of the host, a bracketed IPv6 literal included.
                # The method, the credential, that address and the TLS choice are
                # one snapshot under the account lock, the one every account save
                # holds, so a method switch or an address save landing mid-test
                # cannot make the credential answer for the origin the earlier
                # settings checked: the send carries the snapshot's own credential
                # to its own origin, or nothing at all once the account it
                # captured is no longer the API key one.
                from media_servers.plex_account import ACCOUNT_LOCK, account_url

                with ACCOUNT_LOCK:
                    auth_method = settings.plex.get("auth_method", "apikey")
                    verified_token = (
                        settings.plex.get(
                            "token" if auth_method == "oauth" else "apikey"
                        )
                        or None
                    )
                    trusted = normalized_origin(account_url(settings.plex))
                    account_verify = plex_account_verify_ssl()
                if (
                    auth_method != "apikey"
                    or trusted is None
                    or normalized_origin(uri) != trusted
                ):
                    return {
                        "success": False,
                        "error": "Refusing to send Plex credentials to an untrusted host",
                    }, 400
                if not verified_token:
                    return _plex_sign_in_required(
                        "Sign in to Plex to test the connection."
                    )

            headers = {
                "X-Plex-Token": verified_token,
                "Accept": "application/json",
                "X-Plex-Client-Identifier": generate_client_id(),
            }

            # No redirects are followed: a server that answers with one is not
            # the server this address was verified for.
            response = requests.get(
                f"{uri}/identity",
                headers=headers,
                timeout=3,
                verify=account_verify,
                allow_redirects=False,
            )

            if response.status_code == 200:
                return {"success": True}
            else:
                return {"success": False}

        except requests.exceptions.Timeout:
            return {"success": False, "error": "Connection timeout"}
        except Exception as e:
            return {"success": False, "error": str(e)}

    @authenticate
    def get(self):
        abort(405, "Method not allowed. Use POST.")


@api_ns_plex.route("plex/select-server")
class PlexSelectServer(Resource):
    @authenticate
    def get(self):
        try:
            server_info = {
                "machineIdentifier": settings.plex.get("server_machine_id"),
                "name": settings.plex.get("server_name"),
                "url": settings.plex.get("server_url"),
                "local": settings.plex.get("server_local", False),
            }

            if server_info["machineIdentifier"]:
                return {"data": server_info}
            else:
                return {"data": None}

        except Exception as e:  # noqa: F841
            return {"data": None}

    post_request_parser = reqparse.RequestParser()
    post_request_parser.add_argument(
        "machineIdentifier", type=str, required=True, help="Machine identifier"
    )
    post_request_parser.add_argument(
        "name", type=str, required=True, help="Server name"
    )
    post_request_parser.add_argument(
        "uri", type=str, required=True, help="Connection URI"
    )
    post_request_parser.add_argument(
        "local", type=str, required=False, default="false", help="Is local connection"
    )
    post_request_parser.add_argument(
        "connections",
        type=list,
        location="json",
        required=False,
        help="All available connection URIs",
    )

    @authenticate
    @api_ns_plex.doc(parser=post_request_parser)
    def post(self):
        args = self.post_request_parser.parse_args()
        machine_identifier = args.get("machineIdentifier")
        name = args.get("name")
        connection_uri = args.get("uri")
        connection_local = args.get("local", "false").lower() == "true"
        connections = args.get("connections", [])

        # The sign-in token cannot be typed again, so a new server address is
        # accepted only when plex.tv itself lists it for this server: the token
        # never follows an address the caller just typed. Every address the
        # selection would store is checked, and nothing is stored when plex.tv
        # cannot be reached. What is stored is the URI plex.tv listed, never
        # the caller's string, so a URL one parser reads differently from
        # another cannot name a listed host while connecting elsewhere.
        #
        # The pick is verified for the account it was read from, and a sign-in
        # landing while plex.tv answers moves it to the account there now: the
        # writes run under the account lock, and the pick retries against the
        # new credential rather than storing an older account's choice beside
        # it.
        from media_servers.plex_account import (
            ACCOUNT_LOCK,
            SIGN_IN_AGAIN,
            plex_tv_server_origins,
            remember_listed_origins,
        )

        if not isinstance(connection_uri, str) or not connection_uri:
            return {
                "error": "A server address is required to select a server",
                "error_code": "server_not_listed",
            }, 400
        if any(not isinstance(url, str) for url in (connections or [])):
            return {
                "error": "Plex did not list every connection for the selected server",
                "error_code": "server_not_listed",
            }, 400
        unique_addresses = []
        for url in (connection_uri, *(connections or [])):
            if url and url not in unique_addresses:
                unique_addresses.append(url)
        for _attempt in range(3):
            token = get_decrypted_token()
            if not token:
                return _plex_sign_in_required("Sign in to Plex to choose a server.")
            listed = plex_tv_server_origins(token, machine_identifier)
            if listed is SIGN_IN_AGAIN:
                return _plex_sign_in_required(
                    "Sign in to Plex again to choose a server."
                )
            if listed is None:
                return {
                    "error": "Plex could not be reached to verify the server address",
                    "error_code": "plex_unreachable",
                }, 400
            origins, uris = listed
            missing = [
                url for url in unique_addresses if normalized_origin(url) not in origins
            ]
            if not unique_addresses or missing:
                return {
                    "error": "Plex does not list this address for the selected server",
                    "error_code": "server_not_listed",
                }, 400
            with ACCOUNT_LOCK:
                if get_decrypted_token() != token:
                    # A newer account signed in under the ask, so its own pick,
                    # already stored by its own flow, is not overwritten by
                    # this one. The pick is verified for the account there now.
                    continue
                # Store the URI plex.tv returned for each connection, not the string
                # the request typed.
                stored_uri = uris[normalized_origin(connection_uri)]
                stored_connections = [
                    uris[normalized_origin(url)] for url in unique_addresses
                ]
                remember_listed_origins("oauth", token, machine_identifier, listed)

                settings.plex.server_machine_id = machine_identifier
                settings.plex.server_name = name
                settings.plex.server_url = stored_uri
                settings.plex.server_local = connection_local
                # Store all connection URIs for round-robin fallback
                settings.plex.server_connections = stored_connections
                write_config()
                # A different server is a different destination URL. The token is
                # unchanged and is deliberately not resent, and switching servers is not
                # itself a sign-in, so it leaves the instance toggle alone: the PIN step
                # above already switched the row back on, and a first sign-in creates
                # the row here already enabled.
                sync_plex_account()

                return {
                    "data": {
                        "success": True,
                        "server": {
                            "machineIdentifier": machine_identifier,
                            "name": name,
                            "url": settings.plex.server_url,
                            "local": settings.plex.server_local,
                        },
                    }
                }
        return {
            "error": "The Plex account changed while the server was being chosen; "
            "choose the server again",
            "error_code": "account_changed",
        }, 400


@api_ns_plex.route("plex/webhook/create")
class PlexWebhookCreate(Resource):
    post_request_parser = reqparse.RequestParser()

    @authenticate
    @api_ns_plex.doc(parser=post_request_parser)
    def post(self):
        try:
            decrypted_token = get_decrypted_token()
            if not decrypted_token:
                raise UnauthorizedError()  # noqa: F405

            # Update plexapi device name before using the library
            _update_plexapi_headers()

            # Import MyPlexAccount here to avoid circular imports
            from plexapi.myplex import MyPlexAccount

            # Create account instance with OAuth token
            account = MyPlexAccount(token=decrypted_token)

            # Check if user has Plex Pass with webhooks feature
            has_webhooks, error_msg = check_plex_pass_feature(account, "webhooks")
            if not has_webhooks:
                logger.warning(f"Plex Pass check failed for webhooks: {error_msg}")
                return {"error": error_msg}, 403

            # Build webhook URL for this Bazarr instance
            # Try to get base URL from settings first, then fall back to request host
            configured_base_url = getattr(settings.general, "base_url", "").rstrip("/")

            # Get the API key for webhook authentication
            apikey = getattr(settings.auth, "apikey", "")
            if not apikey:
                logger.error("No API key configured - cannot create webhook")
                return {
                    "error": "No API key configured. Set up API key in Settings > General first."
                }, 400

            # Get instance name for webhook identification
            instance_name = settings.general.get("instance_name", "Bazarr")
            instance_param = quote_plus(instance_name)

            scheme = "https" if request.is_secure else "http"

            host = settings.general.get("hostname", None)
            if not host:
                logger.error(
                    "Hostname must be configured in General Settings before creating webhooks. This prevents "
                    "host header poisoning attacks."
                )
                return {
                    "error": "Hostname must be configured in General Settings before creating webhooks. "
                    "This prevents host header poisoning attacks."
                }, 400

            if configured_base_url:
                webhook_url = f"{scheme}://{host}{configured_base_url}/api/webhooks/plex?apikey={apikey}&instance={instance_param}"
                logger.info(
                    f"Using configured base URL for webhook: {scheme}://{host}{configured_base_url}/api/webhooks/plex (instance: {instance_name})"
                )
            else:
                webhook_url = f"{scheme}://{host}/api/webhooks/plex?apikey={apikey}&instance={instance_param}"
                logger.info(
                    f"Using request host for webhook (no base URL configured): {scheme}://{host}/api/webhooks/plex (instance: {instance_name})"
                )
                logger.info(
                    "Note: If Bazarr is behind a reverse proxy, configure Base URL in General Settings for better reliability"
                )

            # Get existing webhooks
            existing_webhooks = account.webhooks()
            existing_urls = []

            for webhook in existing_webhooks:
                try:
                    if hasattr(webhook, "url"):
                        existing_urls.append(webhook.url)
                    elif isinstance(webhook, str):
                        existing_urls.append(webhook)
                    elif isinstance(webhook, dict) and "url" in webhook:
                        existing_urls.append(webhook["url"])
                except Exception as e:
                    logger.warning(f"Failed to process existing webhook {webhook}: {e}")
                    continue

            if webhook_url in existing_urls:
                return {
                    "data": {
                        "success": True,
                        "message": "Webhook already exists",
                        "webhook_url": webhook_url,
                    }
                }

            # Add the webhook
            updated_webhooks = account.addWebhook(webhook_url)

            logger.info(f"Successfully created Plex webhook: {webhook_url}")

            return {
                "data": {
                    "success": True,
                    "message": "Webhook created successfully",
                    "webhook_url": webhook_url,
                    "total_webhooks": len(updated_webhooks),
                }
            }

        except BadRequest as e:
            if _refused_plex_pass(e):
                logger.warning(
                    f"plex.tv refused to create a webhook without Plex Pass: {e}"
                )
                return {"error": _plex_pass_required("webhooks")}, 403
            error_msg = str(e)
            logger.error(f"Plex API rejected webhook creation: {error_msg}")

            # Parse common Plex error scenarios
            if "422" in error_msg:
                if "1998" in error_msg or "validation" in error_msg.lower():
                    return {
                        "error": "Plex rejected the webhook. This usually means:\n"
                        "1. Plex Pass subscription is required but not active\n"
                        "2. The webhook URL is not publicly accessible\n"
                        "3. Maximum webhook limit reached (check plex.tv/webhooks)\n"
                        f"Technical details: {error_msg}"
                    }, 422

            return {"error": f"Plex API error: {error_msg}"}, 502

        except UnauthorizedError:  # noqa: F405
            return _plex_sign_in_required("Sign in to Plex to manage webhooks.")
        except Exception as e:
            logger.error(f"Failed to create Plex webhook: {e}")
            return {"error": f"Failed to create webhook: {str(e)}"}, 502


def _webhook_listing(webhooks, subscription):
    return {
        "data": {
            "webhooks": webhooks,
            "count": len(webhooks),
            "plexPassSubscription": subscription,
        }
    }


@api_ns_plex.route("plex/webhook/list")
class PlexWebhookList(Resource):
    @authenticate
    def get(self):
        try:
            decrypted_token = get_decrypted_token()
            if not decrypted_token:
                raise UnauthorizedError()  # noqa: F405

            # Update plexapi device name before using the library
            _update_plexapi_headers()

            from plexapi.myplex import MyPlexAccount

            account = MyPlexAccount(token=decrypted_token)

            subscription = {
                "active": account.subscriptionActive,
                "has_webhooks_feature": "webhooks" in account.subscriptionFeatures,
                "plan": getattr(account, "subscriptionPlan", None),
            }
            # Without Plex Pass, plex.tv refuses the webhooks endpoint. The page
            # only needs to know that, to show its Plex Pass notice, so it is
            # told so instead of asking for a list that cannot come.
            if not subscription["has_webhooks_feature"]:
                return _webhook_listing([], subscription)
            try:
                webhooks = account.webhooks()
            except BadRequest as e:
                if not _refused_plex_pass(e):
                    raise
                # The account said it has the feature, so this is worth a line.
                logger.info(f"plex.tv refused to list webhooks without Plex Pass: {e}")
                return _webhook_listing(
                    [], dict(subscription, has_webhooks_feature=False)
                )
            webhook_list = []

            for webhook in webhooks:
                try:
                    # Handle different webhook object types
                    if hasattr(webhook, "url"):
                        webhook_url = webhook.url
                    elif isinstance(webhook, str):
                        webhook_url = webhook
                    elif isinstance(webhook, dict) and "url" in webhook:
                        webhook_url = webhook["url"]
                    else:
                        logger.warning(
                            f"Unknown webhook type: {type(webhook)}, value: {webhook}"
                        )
                        continue

                    webhook_list.append({"url": webhook_url})
                except Exception as e:
                    logger.warning(f"Failed to process webhook {webhook}: {e}")
                    continue

            return _webhook_listing(webhook_list, subscription)

        except UnauthorizedError:  # noqa: F405
            return _plex_sign_in_required("Sign in to Plex to manage webhooks.")
        except Exception as e:
            logger.error(f"Failed to list Plex webhooks: {e}")
            return {"error": f"Failed to list webhooks: {str(e)}"}, 502


@api_ns_plex.route("plex/webhook/delete")
class PlexWebhookDelete(Resource):
    post_request_parser = reqparse.RequestParser()
    post_request_parser.add_argument(
        "webhook_url", type=str, required=True, help="Webhook URL to delete"
    )

    @authenticate
    @api_ns_plex.doc(parser=post_request_parser)
    def post(self):
        # Outside the try, so a request without the URL is answered 400.
        args = self.post_request_parser.parse_args()
        webhook_url = args.get("webhook_url")
        try:
            logger.info(f"Attempting to delete Plex webhook: {webhook_url}")

            decrypted_token = get_decrypted_token()
            if not decrypted_token:
                raise UnauthorizedError()  # noqa: F405

            # Update plexapi device name before using the library
            _update_plexapi_headers()

            from plexapi.myplex import MyPlexAccount

            account = MyPlexAccount(token=decrypted_token)

            # First, let's see what webhooks actually exist
            existing_webhooks = account.webhooks()
            logger.info(
                f"Existing webhooks before deletion: {[str(w) for w in existing_webhooks]}"
            )

            # Delete the webhook
            account.deleteWebhook(webhook_url)

            logger.info(f"Successfully deleted Plex webhook: {webhook_url}")

            return {
                "data": {"success": True, "message": "Webhook deleted successfully"}
            }

        except UnauthorizedError:  # noqa: F405
            return _plex_sign_in_required("Sign in to Plex to manage webhooks.")
        except Exception as e:
            if _refused_plex_pass(e):
                logger.warning(
                    f"plex.tv refused to delete a webhook without Plex Pass: {e}"
                )
                return {"error": _plex_pass_required("webhooks")}, 403
            logger.error(f"Failed to delete Plex webhook: {e}")
            return {"error": f"Failed to delete webhook: {str(e)}"}, 502


@api_ns_plex.route("plex/autopulse/config")
class PlexAutopulseConfig(Resource):
    get_request_parser = reqparse.RequestParser()

    @authenticate
    @api_ns_plex.doc(parser=get_request_parser)
    def get(self):
        try:
            decrypted_token = get_decrypted_token()
            if not decrypted_token:
                raise UnauthorizedError()  # noqa: F405

            # Use config generator from utilities (handles OAuth and decryption internally)
            from utilities.autopulse_webhook import generate_autopulse_config

            config = generate_autopulse_config()

            if config:
                return {"data": config}
            else:
                return {"error": "Failed to get Plex configuration for Autopulse"}, 400

        except UnauthorizedError:  # noqa: F405
            return _plex_sign_in_required(
                "Sign in to Plex to generate an Autopulse configuration."
            )
        except Exception as e:
            logger.error(f"Failed to get Autopulse config: {e}")
            return {"error": f"Failed to get Autopulse config: {str(e)}"}, 500
