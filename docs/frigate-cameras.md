# Frigate cameras

Frigate runs as one pod in `default` (`workloads/frigate/`). `config-tpl.yaml` is a ConfigMap holding a config *template*; the `config-subst` init container runs `envsubst` over it into `/config/config.yml` on the `frigate-config` PVC. Every camera therefore appears twice in that template — `cameras.<name>` and `go2rtc.streams.<name>` — under the same name.

## The camera name is used everywhere

The key is not cosmetic: it is the go2rtc stream name (live view), the MQTT topic segment, the Home Assistant entity suffix, the recording directory `/media/frigate/recordings/<date>/<hour>/<name>/`, and the label in the UI.

Naming rule (decided 2026-12-10, as more direct-RTSP cameras arrive):

- Cameras that are channels on the Reolink NVR keep `camNN`. The number is the channel in the stream path (`h264Preview_0N_main` / `_sub`), so there the name *is* the address.
- Every other camera is named for where it is, not for its model or brand: `dining_room`. Short, stable, readable in HA — brands change, rooms do not.
- The vault/env keys are per camera and carry brand + room + mount: `SONOFF_DINING_ROOM_WINDOW_USER` / `_PASS`. The env key records provenance; the camera key stays short. The next camera follows `<BRAND>_<ROOM>_<MOUNT>_*`.

## Inventory

| key | source | notes |
|---|---|---|
| `cam01`–`cam06` | Reolink NVR, `rtsp://$NVR_USER:$NVR_PASS@$NVR_HOST/h264Preview_0N_*` | `_main` for the LPR cameras, `_sub` for the rest; hardware-decode preset differs per camera |
| `cam08` | eufy doorbell, `192.168.5.59/live0` | no audio track |
| `dining_room` | Sonoff, `192.168.5.81:554/av_stream/ch0` | H.264 2304x1296@10 with PCM A-law 8 kHz mono audio; audio is **not** enabled |

Every camera credential lives in the single KV entry `consumers/data/john2143-com/default/frigate-creds`, rendered into `Secret/default/frigate-creds` by the `frigate-creds` ExternalSecret. There is deliberately no per-camera Secret: the pod receives all camera credentials regardless, so splitting the identity adds files without adding isolation.

## Adding a camera

1. `cameras.<name>` — copy the closest existing block. For a direct-RTSP camera (not an NVR channel) the working defaults are: `detect: 1280x720@5`, `hwaccel_args: "preset-nvidia-h264"`, roles `record` + `detect`, the shared object list, 7-day `active_objects` recording, 30-day snapshots — and no `lpr`, `zones` or `audio` until the frame is known and audio is actually wanted.
2. `go2rtc.streams.<name>` — the same URL. Live view resolves a camera to a stream of the same name; without it recording still works but live view breaks.
3. Add `<NAME>_USER` / `<NAME>_PASS` to the `config-subst` init container's env, reading from `frigate-creds`.
4. Seed the keys with `bao kv patch` on the existing entry — never `put`, which replaces the entry — then force ESO. Both steps are in `adding-a-secret.md` §2 and §5.
5. Merge, then verify below. A missing `secretKeyRef` key fails the whole pod in the init container, not just the one camera, so seed and force-sync *before* the Deployment rolls.

Detect resolution is a GPU-budget decision, not a fidelity one. One ONNX detector serves every camera, so each new camera at 1080p@6 costs real inference and NVDEC time. Start at 720p@5 and raise it only if detections are being missed.

## Verifying a camera

The pod's own stats are the truth; the UI can lag.

```fish
# camera_fps > 0 means frames are being read and processed
kubectl exec -n default deploy/frigate -- python3 -c "import json,urllib.request;s=json.load(urllib.request.urlopen('http://127.0.0.1:5000/api/stats'));print({k:(v['camera_fps'],v['process_fps']) for k,v in s['cameras'].items()})"

# segments written: directories are per hour and appear only on motion/events,
# so list the most recent ones rather than assuming the current hour exists
kubectl exec -n default deploy/frigate -- sh -c 'ls -d /media/frigate/recordings/*/*/<name> | tail -3'
```

Startup logs should contain `Camera processor started for <name>` and `Capture process started for <name>`. An ffmpeg auth failure also shows up there as a repeated `401`/`Connection refused` on that camera only.

## Probing a stream before configuring it

`ffprobe` is not on `PATH` in the image; it is at `/usr/lib/ffmpeg/7.0/bin/ffprobe`. Read the URL out of the rendered config inside the pod instead of pasting credentials into a command line:

```fish
kubectl exec -n default deploy/frigate -- python3 -c "import yaml,subprocess;p=yaml.safe_load(open('/config/config.yml'))['cameras']['<name>']['ffmpeg']['inputs'][0]['path'];r=subprocess.run(['/usr/lib/ffmpeg/7.0/bin/ffprobe','-v','error','-rtsp_transport','tcp','-show_entries','stream=codec_type,codec_name,width,height,avg_frame_rate,sample_rate,channels','-of','default=noprint_wrappers=1',p],capture_output=True,text=True);print(r.stdout)"
```

A 2304x1296 stream from a 4MP sensor is 16:9; detect does not have to match it.

## Known gaps

- `dining_room` carries audio that nothing consumes yet: enabling `audio`/`- audio` would follow the five NVR cameras that listen for `bark`/`scream`/`speech`/`yell`, but a dining room is a deliberate privacy decision, so it is a card (Labs task #3358), not a default.
- A pod restart can leave one NVR channel stalled for ~20 seconds (`No frames received from cam02 in 20 seconds`); the watchdog kills and restarts ffmpeg and it recovers. One stall on one channel is not a regression.
