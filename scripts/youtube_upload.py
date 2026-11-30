"""Complete, standalone YouTube upload used by the Almanya24 API client.

This is the same flow the btcedu pipeline runs (btcedu/services/youtube_service.py),
reduced to one file so it can be reviewed on its own:

1. OAuth 2.0 (installed app) for the operator's own channel, token cached locally.
2. channels.list(mine=True) to confirm the expected channel before uploading.
3. videos.insert (resumable) with title, description, tags, privacy and the
   "altered or synthetic content" disclosure (status.containsSyntheticMedia).
4. thumbnails.set and captions.insert when the files are given.

Usage:
    python scripts/youtube_upload.py --video draft.mp4 --title "..." \
        --description-file description.txt --channel-id UC... \
        [--thumbnail thumb.jpg] [--captions subtitles.tr.srt] \
        [--privacy unlisted] [--dry-run]

Requires: google-api-python-client, google-auth-oauthlib.
"""

import argparse
import json
import sys
from pathlib import Path

SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube",
    "https://www.googleapis.com/auth/youtube.force-ssl",
]


def credentials(client_secrets: Path, token_file: Path):
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow

    creds = None
    if token_file.exists():
        creds = Credentials.from_authorized_user_file(str(token_file), SCOPES)
    if creds and creds.expired and creds.refresh_token:
        creds.refresh(Request())
    if not creds or not creds.valid:
        flow = InstalledAppFlow.from_client_secrets_file(str(client_secrets), SCOPES)
        # Fixed port, no browser: works headless over `ssh -L 8085:localhost:8085`.
        creds = flow.run_local_server(port=8085, open_browser=False)
    token_file.write_text(creds.to_json(), encoding="utf-8")
    token_file.chmod(0o600)
    return creds


def build_body(args) -> dict:
    return {
        "snippet": {
            "title": args.title[:100],
            "description": args.description[:5000],
            "tags": args.tags,
            "categoryId": args.category_id,
            "defaultLanguage": args.language,
        },
        "status": {
            "privacyStatus": args.privacy,
            "containsSyntheticMedia": True,
            "selfDeclaredMadeForKids": False,
        },
    }


def upload(args) -> str:
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaFileUpload

    youtube = build(
        "youtube",
        "v3",
        credentials=credentials(args.client_secrets, args.token_file),
        cache_discovery=False,
    )

    channels = youtube.channels().list(part="id,snippet", mine=True).execute().get("items", [])
    channel_ids = [item["id"] for item in channels]
    if args.channel_id and args.channel_id not in channel_ids:
        sys.exit(f"Authorised channel {channel_ids} is not the expected {args.channel_id}.")

    media = MediaFileUpload(
        str(args.video), mimetype="video/mp4", resumable=True, chunksize=10 << 20
    )
    request = youtube.videos().insert(
        part="snippet,status", body=build_body(args), media_body=media
    )
    response = None
    while response is None:
        status, response = request.next_chunk()
        if status:
            print(f"uploaded {int(status.progress() * 100)} %")
    video_id = response["id"]
    print(f"video: https://www.youtube.com/watch?v={video_id}")

    if args.thumbnail:
        youtube.thumbnails().set(
            videoId=video_id, media_body=MediaFileUpload(str(args.thumbnail))
        ).execute()
        print("thumbnail set")
    if args.captions:
        youtube.captions().insert(
            part="snippet",
            body={"snippet": {"videoId": video_id, "language": args.language, "name": ""}},
            media_body=MediaFileUpload(str(args.captions), mimetype="application/octet-stream"),
        ).execute()
        print("captions uploaded")
    return video_id


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--video", type=Path, required=True)
    parser.add_argument("--title", required=True)
    parser.add_argument("--description-file", type=Path, required=True)
    parser.add_argument("--tags", nargs="*", default=["haberler", "almanya", "türkçe", "almanya24"])
    parser.add_argument("--category-id", default="25")
    parser.add_argument("--language", default="tr")
    parser.add_argument("--privacy", choices=["private", "unlisted", "public"], default="unlisted")
    parser.add_argument("--channel-id", default="")
    parser.add_argument("--thumbnail", type=Path)
    parser.add_argument("--captions", type=Path)
    parser.add_argument("--client-secrets", type=Path, default=Path("data/client_secret.json"))
    parser.add_argument("--token-file", type=Path, default=Path("data/.youtube_credentials.json"))
    parser.add_argument("--dry-run", action="store_true", help="Print the request, call nothing.")
    args = parser.parse_args()

    for path in (args.video, args.description_file, args.thumbnail, args.captions):
        if path is not None and not path.is_file():
            sys.exit(f"File not found: {path}")
    args.description = args.description_file.read_text(encoding="utf-8")

    if args.dry_run:
        print(json.dumps(build_body(args), ensure_ascii=False, indent=2))
        return
    upload(args)


if __name__ == "__main__":
    main()
