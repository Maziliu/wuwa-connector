#!/usr/bin/env python3
import json
import subprocess
import sys
import threading
from dotenv import load_dotenv
import os
import re
import time
import requests

load_dotenv()
BACKEND_API_KEY = os.getenv("BACKEND_API_KEY")
BACKEND_URL = os.getenv("BACKEND_URL")
CLIENT_LOG_PATH = os.environ["CLIENT_LOG_PATH"]
DISCORD_WEBHOOK = os.getenv("DISCORD_WEBHOOK")


def log(message: str, title: str = "", isError: bool = False) -> None:
    if not DISCORD_WEBHOOK:
        return
    requests.post(
        DISCORD_WEBHOOK,
        json={
            "embeds": [
                {
                    "title": "Error" if isError else title,
                    "description": message,
                    "color": 0xED4245 if isError else 0x57F287,
                }
            ]
        },
        headers={"Content-Type": "application/json"},
    )


def decodeBytes(rawBytes: bytes) -> bytearray:
    decoded = bytearray(rawBytes)
    for i in range(len(decoded)):
        byte = decoded[i]
        if (byte & 0x0F) % 2 == 1:
            decoded[i] = byte ^ 0xA5
        else:
            decoded[i] = byte ^ 0xEF
    return decoded


def fileInformation(path: str):
    try:
        fileInfo = os.stat(path)
        return (fileInfo.st_dev, fileInfo.st_ino, fileInfo.st_size)
    except FileNotFoundError:
        return None


def waitForFreshLog(
    logPath: str, previousLogFileInfo, stopEvent: threading.Event, pollInterval: float
) -> bool:
    while not stopEvent.is_set():
        current = fileInformation(logPath)
        if current is not None:
            if (
                previousLogFileInfo is None
            ):  # The previous log file is deleted and created again
                return True
            sameInode = current[:2] == previousLogFileInfo[:2]
            shrunk = current[2] < previousLogFileInfo[2]
            if (
                not sameInode or shrunk
            ):  # The previous log file is not deleted but instead reused and wiped
                return True
        time.sleep(pollInterval)
    return False


def syncConveneAsync(conveneUrl: str) -> None:
    def _post():
        try:
            response = requests.post(
                f"{BACKEND_URL}/wuwa/sync-convene",
                json={"conveneURL": conveneUrl},
                headers={"x-api-key": BACKEND_API_KEY if BACKEND_API_KEY else "", "Content-Type": "application/json"},
                timeout=35,
            )
            response.raise_for_status()
            log(json.dumps(response.json(), indent=2), "Convene Synced")
        except Exception as error:
            log(f"Convene sync failed ({type(error).__name__}): {error}", isError=True)

    threading.Thread(target=_post, daemon=True).start()

MAX_BUFFER_SIZE_IN_CHARACTERS = 200000
OVERLAP_ACROSS_TRIMS_IN_CHARACTERS = 2000
def tailForCredentials(
    logPath: str,
    staleIdentity,
    result: dict,
    stopEvent: threading.Event,
    pollInterval: float = 5.00,
) -> None:
    playerIdPattern = re.compile(r"SetUserId\s*\[playerId:\s*(\d+)\]")
    oauthCodePattern = re.compile(
        r'"oauthCode"\s*:\s*"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"'
    )
    userInfoUrlPattern = re.compile(
        r'https://gar-service\.aki-game\.net/UserRegion/GetUserInfo\?[^\s\]"]+'
    )
    conveneUrlPattern = re.compile(
        r'https://(?:aki-gm-resources-oversea\.aki-game\.net)[^\s"\'<>\[\]]+'
    )
    worldDonePattern = re.compile(r"WorldDoneAndCloseLoading")

    if not waitForFreshLog(logPath, staleIdentity, stopEvent, pollInterval):
        return

    decodedBuffer = ""
    enteredGame = False

    with open(logPath, "rb") as file:
        while not stopEvent.is_set():
            chunk = file.read()
            if not chunk:
                time.sleep(pollInterval)
                continue

            decodedBuffer += decodeBytes(chunk).decode("utf-8", errors="replace")
            searchBuffer = decodedBuffer.replace("\n", "")

            if result.get("playerId") is None:
                playerIdMatches = playerIdPattern.findall(decodedBuffer)
                if playerIdMatches:
                    result["playerId"] = playerIdMatches[-1]

            if result.get("oauthCode") is None:
                oauthMatches = oauthCodePattern.findall(decodedBuffer)
                if oauthMatches:
                    result["oauthCode"] = oauthMatches[-1]

            if result.get("userInfoUrl") is None:
                userInfoMatches = userInfoUrlPattern.findall(searchBuffer)
                if userInfoMatches:
                    result["userInfoUrl"] = userInfoMatches[-1]

            if result.get("conveneUrl") is None:
                conveneUrlMatches = conveneUrlPattern.findall(searchBuffer)
                if conveneUrlMatches:
                    result["conveneUrl"] = conveneUrlMatches[-1]
                    log(f"{result['conveneUrl']}", "Found")
                    syncConveneAsync(result['conveneUrl'])

            if not enteredGame and worldDonePattern.search(decodedBuffer):
                enteredGame = True
                log(f"{json.dumps(result, indent=2)}", "Found")

            if all(
                result.get(key) is not None
                for key in ("playerId", "oauthCode", "userInfoUrl", "conveneUrl")
            ):
                return

            if len(decodedBuffer) > MAX_BUFFER_SIZE_IN_CHARACTERS:
                decodedBuffer = decodedBuffer[-OVERLAP_ACROSS_TRIMS_IN_CHARACTERS:]


if not BACKEND_API_KEY or not BACKEND_URL or not CLIENT_LOG_PATH:
    log("One or more env are None")
    exit(1)

try:
    result = {}
    stopEvent = threading.Event()

    previousLogFileInfo = fileInformation(CLIENT_LOG_PATH)

    tailThread = threading.Thread(
        target=tailForCredentials,
        args=(CLIENT_LOG_PATH, previousLogFileInfo, result, stopEvent),
        daemon=True,
    )
    tailThread.start()

    process = subprocess.Popen(sys.argv[1:])

    process.wait()
    stopEvent.set()
    tailThread.join()

    playerId = result.get("playerId")
    oauthCode = result.get("oauthCode")
    userInfoUrl = result.get("userInfoUrl")

    if (
        not playerId or not oauthCode or not userInfoUrl
    ):  # This sometimes happens (guessing its becuase it uses cached data instead of login)
        log(
            f"No fresh login detected this session "
            f"(playerId={bool(playerId)}, oauthCode={bool(oauthCode)}, "
            f"userInfoUrl={bool(userInfoUrl)})",
            "Skipped",
        )
        exit(0)


    body = {"playerId": playerId, "oauthCode": oauthCode, "userInfoURL": userInfoUrl}

    response = requests.post(
        f"{BACKEND_URL}/wuwa/sync-waveplates",
        json=body,
        headers={"x-api-key": BACKEND_API_KEY, "Content-Type": "application/json"},
    )
    response.raise_for_status()
    inserted = response.json()
    formatted = json.dumps(inserted, indent=2)
    log(formatted, "Inserted")
except Exception as error:
    log(f"Unhandled exception ({type(error).__name__}): {error}", isError=True)
    exit(1)
