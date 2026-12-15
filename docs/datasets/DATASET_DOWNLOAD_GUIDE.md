# Drone dataset download and upload guide — Patch45 HF25

## Run before the platform is started

The dataset downloader runs from `SETUP_AI_STACK.bat`; backend and frontend services do not need to be running. The shared persistent data root must be available. If the AI setup menu reports that it has fallen back to an isolated workspace, menu 4 is blocked so the datasets are not saved somewhere the platform cannot see.

1. Run `SETUP_AI_STACK.bat`.
2. Select **4. Download / resume dataset drone, verify, extract, register, catalogue and storage**.
3. Select one catalogue number. `A` downloads all currently eligible packages one at a time after showing the aggregate estimate. `R` resumes failed/interrupted web jobs; selecting the same dataset again also resumes its partial files. `I` imports an archive already placed in the CMD inbox. `S` displays catalogue and storage.
4. When download succeeds, the same workflow verifies checksums/archives, extracts safely and registers the dataset. It does not start training automatically.
5. Select **5. Analyse / prepare dataset / training** only after reviewing license rights and source grouping.

Automatic acquisition is capped at **strictly less than 10,000,000,000 bytes per dataset**, and the verified extracted size must also remain below 10 GB. Exact sizes are resolved from Zenodo/Figshare metadata where possible. Google Drive entries use conservative catalogue estimates and a storage margin. Unknown size, inaccessible source, package >=10 GB, extracted package >=10 GB or insufficient storage is not silently installed.

## Current automatic-download catalogue

| Dataset | Download package | Rights / training gate |
|---|---|---|
| AU-AIR | Images archive + annotation JSON; about 2.2 GB | CC BY 4.0 listed; operator reviews before training |
| MOBDrone | `MOBDrone_videos.zip` + 3 annotation JSON files; about 5.66 GB | CC BY listed; the 243 GB `images.zip` is excluded |
| UAVDT | `UAVDT.zip`; about 4 GB | Zenodo record 14575517 lists CC BY 4.0; preserve attribution/provenance |
| VisDrone DET | Train, val and test-dev archives; about 1.79 GB | Release rights are not established here; stays `permission_required` until reviewed |
| M3OT | All public Figshare article files; about 9.51 GB catalogue estimate | CC BY 4.0; exact API file inventory/size checked at runtime; extraction must also be under 10 GB |
| DEWIL | Public Zenodo ZIP; about 0.48 GB | Zenodo record lists CC BY 4.0; operator review before training |
| DroneCrowd | ECCV2020 challenge subset; about 1.03 GB | Benchmark/research terms require review; no automatic production approval |
| Songdo Traffic one-day sample | 20 trajectory archives for 2022-10-04 plus orthophotos, master frames, segmentations and source notes; about 4.7 GB estimate | CC BY 4.0; this is a one-day subset, not the complete record |

## Manual download and upload only

- **Songdo Vision v2** — about 16.1 GB; automatic download is disabled.
- **Complete Songdo Traffic** — about 41 GB; automatic download is disabled.
- **UAVid, Mid-Air, WebUAV-3M, Okutama-Action, UAV123, DUT-VTUAV and EPFL Mini-drone** — manual source/access/size/rights review is required.

Download those datasets from their official source pages, then upload the original archive through the frontend or place it in the CMD inbox. Do not rename annotation files or delete source license/README files.

## Where to upload

- Frontend: **AI & Model → UAIP Control Plane → Dataset Manager → Upload dataset archive**.
- Browser upload staging: `data/datasets/incoming` (the UI shows the exact resolved persistent path).
- CMD/PowerShell manual import: `data/datasets/inbox`; choose menu 4 → `I`.
- Automatic download assets: `data/datasets/incoming/<dataset_id>/<version>/assets`.
- Persistent manifests: `data/datasets/manifests`.
- Download job state: `data/datasets/download_jobs`.
- Safely extracted raw data: `data/datasets/raw/<dataset_id>/<version>`.
- Prepared training packages: `data/datasets/processed`.

The ZIP patch contains the downloader and integrations, not the multi-gigabyte dataset binaries. The binaries are downloaded from their official sources when menu 4 or the frontend Download action is run on the target PC.

## Training limitations

- A completed download is not proof of commercial rights. License status remains `unknown` or `permission_required` until an operator reviews the exact record.
- VisDrone DET has a source-preserving converter from the original eight-column annotation TXT format to YOLO labels; original annotations are retained.
- Other COCO, MOT, RGB-thermal, video and multimodal packages are registered and analysed, but are not automatically forced through the YOLO trainer. A dataset needs a matching adapter, valid train/val/test splits and source-group review before training.
- Training outputs are checkpoints/experiments only; no model is automatically promoted to production.
