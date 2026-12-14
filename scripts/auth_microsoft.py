"""One-time Microsoft sign-in with a device code; works inside the container.

    docker exec -it claude-assistant python -m scripts.auth_microsoft

Open the link it prints on any device, enter the code, and sign in.
"""
from app.sources.microsoft import SCOPES, msal_app, save_cache


def main() -> None:
    app, cache = msal_app()
    flow = app.initiate_device_flow(scopes=SCOPES)
    if "user_code" not in flow:
        raise SystemExit(f"Could not start sign-in: {flow}")
    print(flow["message"], flush=True)
    result = app.acquire_token_by_device_flow(flow)
    if "access_token" not in result:
        raise SystemExit(f"Sign-in failed: {result.get('error_description', result)}")
    save_cache(cache)
    print(f"Signed in as {result.get('id_token_claims', {}).get('preferred_username', 'your account')}.")


if __name__ == "__main__":
    main()
