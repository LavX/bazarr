# coding=utf-8

from .client import EmbyClient
from media_servers.http import MediaServerError


def emby_test_connection(url: str, apikey: str, verify_ssl: bool = True) -> dict:
    try:
        with EmbyClient(url, apikey, verify_ssl) as client:
            return client.test_connection()
    except MediaServerError as error:
        return {"success": False, "error_code": error.code}
    except Exception:
        return {"success": False, "error_code": "connection_error"}


def emby_get_libraries(url: str, apikey: str, verify_ssl: bool = True) -> dict:
    try:
        with EmbyClient(url, apikey, verify_ssl) as client:
            rows = client.get_libraries()
    except MediaServerError as error:
        return {"data": [], "error_code": error.code}
    except Exception:
        return {"data": [], "error_code": "connection_error"}
    if not isinstance(rows, list):
        return {"data": [], "error_code": "invalid_response"}
    libraries = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        lib_id = row.get("ItemId") or row.get("Id")
        name = row.get("Name")
        if (
            not isinstance(lib_id, str)
            or not lib_id.strip()
            or not isinstance(name, str)
            or not name.strip()
        ):
            continue
        raw_paths = row.get("Locations")
        paths = (
            [p for p in raw_paths if isinstance(p, str)]
            if isinstance(raw_paths, list)
            else []
        )
        libraries.append(
            {
                "id": lib_id.strip(),
                "name": name.strip(),
                "type": str(row.get("CollectionType") or "").strip().lower(),
                "paths": paths,
            }
        )
    return {"data": libraries, "error_code": None}
