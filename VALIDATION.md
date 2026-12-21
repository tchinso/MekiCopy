# MekiCopy 검증

## 2026-12-22 영상 하드서브 자막 번역(Beta)

### 구현 요약
- 작업 선택 맨 아래에 **영상 파일의 하드서브된 자막을 번역(Beta)** 메뉴와 전용 탭을 추가하고, 기존 MekiSubtitle 창을 `hardsub` 모드로 확장했다. 음성 모드와 하드서브 모드는 하나의 `subtitle_window` 소유권을 공유하며, 반대 모드로 들어갈 때 유휴 창은 닫고 새로 열며 실행 중이면 앞으로 가져와 안내한다.
- 새 `meki_hardsub_pipeline.py`가 FFmpeg 한 프로세스로 영상을 디코딩해 0.5초(500ms) 간격으로 화면 하단을 P6 PPM으로 잘라 읽는다. `crop=...h=ceil(ih*P/100):y=ih-oh`로 1~100% 하단 범위를 적용하고, 회전 메타데이터는 FFmpeg 자동 회전을 따른다. OCR은 `mekicopy_ocr.recognize_image`를 통해 MeikiOCR·PP-OCRv6 small·medium만 사용하며 Windows OCR은 거부한다.
- 인식 결과는 정확히 같은 연속 문자열만 병합한다. 새 문구는 직전 빈 샘플 시각(없으면 영상 시작)까지 소급하고, 다른 문구가 바로 바뀌면 이전 마지막 인식 시각과 새 첫 인식 시각의 중간에서 나눈다. 빈 샘플은 활성 자막을 그 시각에 닫고 다음 자막의 소급 한계로 남긴다. 빈 구간 사이의 같은 문구는 별도 자막이며 마지막 자막은 영상 끝에서 닫는다.
- `meki_subtitle_pipeline`의 경로 검증과 인식 후 SRT 게시·번역 로직을 `_resolve_subtitle_paths`·`publish_subtitle_results`로 추출해 음성·OCR이 공유한다. 원문 SRT를 먼저 저장하고 모든 번역과 한국어 SRT 게시가 성공한 경우에만 원문을 삭제한다.
- 설정 `하단 인식 범위 (%)`(기본 15, 1~100 정규화)와 `한국어로 번역하지 않음` 기본값을 추가했다. 하드서브 도구 창은 작업별로 이 선택을 바꿀 수 있으며, 설정 저장으로 기본값이 실제 바뀐 경우에만 유휴 창에 반영한다. 메인 창 높이/최소 높이는 390/382로 늘렸다.

### 검증 결과
- 영향 테스트: `tests.test_meki_hardsub_pipeline tests.test_meki_subtitle_pipeline tests.test_meki_subtitle_window tests.test_translation_settings_ui` **109개 통과**.
- 전체 소스: `python -m unittest discover -s tests` **702개 통과, 4개 skipped**. Node worker 테스트 3파일 **23개 통과**. `mekicopy.py --self-test-ui`(격리 데이터 디렉터리) 종료 코드 0.
- `tests/probe_hardsub.py --engine all`: **PASS**. 실제 FFmpeg/FFprobe로 합성 영상(무음)의 15/50/100% 픽셀 잘라내기 일치, 홀수 높이 181(15%→28행), 4fps 2.25초 영상 샘플 [0,500,1000,1500,2000]ms, 90도 회전 메타데이터(540x960→144행), 취소 후 FFmpeg 프로세스 종료를 확인했다. 실제 MeikiOCR(일본어)과 PP-OCRv6 small·medium(일본어·영어·중국어)가 각각 4개 cue와 시각(예: 0.5→1.75초 분할)을 일치시켰고, 원문 전용 경로의 번역 호출은 0회였다.
- **실제 HYTrans 서버 번역은 사용하지 않았다.** probe의 번역은 결정적 대체 함수(`[KO] …`)로 검증했다. 실제 사용자 영상·실제 번역 서비스·장시간 영상은 미검증이다.

### 최종 빌드 (소스 수정 반영)
- 격리 출력 루트: `C:\Users\chuum\Documents\GitHub\MekiCopy\.release-staging\hardsub-68a256177d8e42cb81728faf788c0d1f`
- Lite: 종료 코드 0, `smokeTested=true`, `skippedSmokeTests` 없음, ZIP 509,427,422 bytes, SHA-256 `76e062dd4e9bef17659109f73d1ebd4e7c48988539076fbacd67146f87489f90` (체크섬 파일과 일치). 전체 소스·Node·EXE 자체검사 포함.
- Full: 종료 코드 0, `smokeTested=true`, `skippedSmokeTests` 없음, ZIP 6,013,959,621 bytes, SHA-256 `4ff2f3cbeba1207cdc433d883b827c73d840d1e06158fd3b762aca27ecb74370` (체크섬 파일과 일치). Lite 실행 파일을 `-ReuseLiteBuild`로 재사용했고 `verify-parity` 통과.
- 두 manifest의 `sourceFingerprint`: `7495ebee05c82dcbb81ee5e18d4fd02951e72fa48b277026f156d7b491ec95b3`.
- 빌드는 Windows PowerShell 5.1 실행 정책 때문에 별도 `powershell.exe -ExecutionPolicy Bypass -File` 자식 프로세스로 실행했으며 시스템 정책은 변경하지 않았다. Node는 DSH 번들 `node.exe`(v24.22.3)를 빌드 프로세스 PATH에만 추가했다. 기존 사용자 설정 파일과 이전 배포본은 변경하지 않았다.

## 2026-12-20 화면 전체 실시간 번역(Beta) — 위치별 다중 표시

### 구현 요약
- 메뉴에 **화면 전체를 실시간으로 번역(Beta)**을 추가하고 기존 수동 `screen`과 분리된 전용 페이지를 만들었다. 인식 대상(모니터/창), 미리보기, 번역 엔진·표시기 실행, 연결 확인, 시작·중지·취소를 이 화면에서 한다.
- MeikiOCR·PP-OCRv6 small·medium의 OCR 결과를 문자열로 합치기 전에 줄별 물리픽셀 사각형을 보존한다. 같은 문단의 줄만 묶고, 원문별로 `resetContext=True`·`screen-auto:<세션 UUID>:<블록 ID>`로 독립 번역한다. 같은 문구가 여러 위치에 있으면 요청 하나로 두 위치에 표시한다.
- 새 `MekiOverlayer2`는 모니터별 투명 캔버스에 여러 번역문을 동시에 표시한다. 가변 글꼴 크기·자동 줄바꿈·주변 빈 공간 확장·말줄임, 클릭 통과, 포커스 비탈취를 지원한다.
- 캡처 제외: 32×32 고대비 검사 패턴을 그린 뒤 before/during/after 캡처를 실제로 비교한다. 통과한 경우에만 표시 중 캡처(EXCLUDED)를 허용하고, 꺼져 있거나 불확실하면 hide ACK → 캡처 → resume ACK를 사용한다. 검사 캡처는 실제 QtTaskRunner 작업 키 `screen-auto-verify-capture`로 실행한다.
- preflight는 HYTrans `/health` 1회와 `/ready` 1회로 앱·backend·model·sourceLanguage·dtype을 검증하고, MekiOverlayer2 configure ACK·별도 ping ACK까지 generation/seq 일치를 확인한 뒤에만 시작한다. 준비·미리보기 작업은 operation ID와 취소 Event로 stale 콜백을 무시한다.
- 번역 캐시는 위치·블록 ID를 뺀 (backend, model, api fingerprint, 원문 언어, 대상 언어, 정규화 원문) 키의 512개 LRU다. 실패는 1·2·4초 backoff하고 3회 뒤 HYTrans 준비 상태를 비동기 확인한다.

### 단위·UI 검증
- `python -m unittest discover -s tests`: **641개 통과, 4개 skipped**. 신규·보강: `test_screen_workflow` 30, `test_screen_capture` 16, `test_screen_realtime` 16, `test_screen_regions` 14, `test_screen_ocr` 19, `test_screen_probe` 7, `test_screen_preview` 5, `test_screen_realtime_probe` 4 등.
- `mekicopy.py --self-test-ui`: 종료 코드 0. 새 메뉴 순서, 전용 Beta 페이지, Windows OCR 차단 문구, 버튼 상태를 확인.
- `meki_overlayer2.py --self-test`: 합성 프레임 적용·교체·제거·종료 OK.

### 실제 화면 통합 probe (1920×1080, 125%, 단일 모니터, 실제 OCR·QtTaskRunner·ScreenCaptureCoordinator·MekiOverlayer2, fake 번역기)
- `tests/probe_screen_realtime.py --engine all --scenario all --translator fake`: 세 엔진 모두 PASS.
  - ① 초기 화면에서 OCR 5줄→4블록, 4개 번역 동시 표시 ② 정지 화면 2회 OCR 주기 동안 추가 번역 요청 0 ③ 대사 변경: 새 대사 1회만 요청·이전 대사 제거 ④ 선택지 하나 제거: 3블록 유지 ⑤ 같은 문구 다른 위치 추가: 대역 1회 요청으로 두 위치 표시 ⑥ 창 이동(150×50 물리px): 블록 ID·번역 유지, 좌표만 이동 ⑦ 최소화: 표시 제거·일시정지, 복원: 재검증 후 복귀 ⑧ 실제 ScreenPreviewDialog에서 'はい' 제외: 3블록·재번역 0 ⑨ 빈 화면: clear ACK·모든 표시 제거 ⑩ 지연 번역 중 중지: 늦은 결과로 표시가 되살아나지 않음.
  - 캡처 제외 ON은 자동 검증으로 `EXCLUDED`, verify 캡처 3회 실행, 복원 뒤 `EXCLUDED` 재검증. OFF는 `HIDE_BEFORE_CAPTURE`이고 hide ACK·resume ACK 각 1회를 실제로 확인.
  - ppocr_v6_small은 선택지 제거 중 메뉴 OCR 문자열 공백이 달라져 1회 추가 번역이 있었다. OCR 원문의 한 글자 차이도 새 텍스트로 처리한다는 계약 때문에 정상 동작이며, probe는 이를 jitter로 기록하고 수용했다.
  - 대표 엔진 meikiocr OFF 경로에서 hide 요청→성공 ACK p50 10.5ms, resume 요청→성공 ACK p50 21.2ms(표본 1).
- **실제 HYTrans 검증은 하지 못했다.** 실행 중인 HYTrans(6996 포트)가 없었고, 이번 검사에서는 결정적 fake 한국어 번역기를 사용했다. `--translator hytrans` 경로는 아직 구현하지 않았다.

### 30초 성능 측정 (워밍업 후, `--benchmark --seconds 30`, 같은 화면·장치)
| OCR | 정적 OCR p50/p95 | 변화 OCR p50/p95 | 표시 ack p50/p95 | 변경→표시 p50/p95 | 삭제→제거 p50/p95 |
|---|---:|---:|---:|---:|---:|
| MeikiOCR | 6.4 / 7.7 ms | 282.6 / 303.9 ms | 21.6 / 32.4 ms | 835.6 / 866.9 ms | 722.0 / 736.9 ms |
| PP-OCRv6 small | 6.5 / 8.1 ms | 731.8 / 769.6 ms | 21.6 / 32.3 ms | 1303.4 / 1322.9 ms | 1152.2 / 1169.2 ms |
| PP-OCRv6 medium | 6.8 / 7.8 ms | 2353.7 / 2490.3 ms | 21.8 / 33.0 ms | 2924.6 / 3132.1 ms | 2469.6 / 2548.9 ms |

- 정적 구간은 동일 프레임 OCR 캐시로 OCR가 빨랐고(56회 표본), 세 엔진 모두 정적 번역 요청은 최초 4회 이후 늘지 않았다. 변화 구간 동적 번역 호출은 6회, 캡처 p50은 약 35~36 ms였다. fake 번역 시간은 1ms 미만으로 반올림되어 p50/p95 0.0s로 표시됐다.
- 최대 동시 작업 수는 이 벤치마크 코드에서 별도로 집계하지 못했다(보고서 값 0은 미계측을 뜻함).

### 최종 빌드 (소스 수정 반영)
- 격리 출력 루트: `C:\Users\chuum\Documents\GitHub\MekiCopy\.release-staging\final-6759e577d44f413f90252262e8da744e`
- Lite: exit 0, smokeTested=true, ZIP 509,370,049 bytes, SHA-256 `e52e91c532351b4a546f051e24cf386dcd16a8c0dc1a93c32a162519a547f226` (체크섬 파일과 일치), ZIP 항목 1277, MekiOverlayer2.exe 포함.
- Full: exit 0, smokeTested=true, ZIP 6,013,901,880 bytes, SHA-256 `e7f1c9d2f8ced854d3a5b2eda7821151d25cb766c98df8e5fe7a35df5f5bb469` (체크섬 파일과 일치), ZIP 항목 1555, MekiOverlayer2.exe 포함.
- 두 manifest의 sourceFingerprint: `d896e58e06c9bb5455dbf97e088d093d83f284c866a8390aef5b26a86889aaf1`. Full은 이번 Lite를 `-ReuseLiteBuild`로 재사용했고 verify-parity 통과.
- 이전 릴리스 산출물과 `.release-staging\verified-63b9ba556e1640048f286caf2d214e5f`는 변경하지 않았다. `build_mekicopy.ps1`에 격리 출력 `-ReleaseOutputRoot` 옵션을 추가해 사용했다.

### 미검증 범위
- 실제 HYTrans 번역 요청 경로(위 사유), 실제 유료 API, 다중 모니터·혼합 DPI, 실제 해상도 변경, 실제 사용자 게임 창에서의 장시간 안정성.
- 위 10개 시나리오는 합성된 실제 창과 실제 OCR/표시기/캡처를 사용했지만 번역 결과는 fake(비어 있지 않은 결정적 한국어 문자열)이다.


## 2026-12-12 VAD 프리셋과 의존성 업데이트

- Python 3.13.18에서 회귀 테스트 486개와 Node.js 브라우저 워커 테스트 23개가 모두 통과했다. 실제 hdTrans 0.9.9 DLL로 번역, 문맥 초기화, 사용자 사전, Qt 오버레이 표시를 검증했다.
- 13초 일본어 MP4를 자막 창에서 처리해 FAST는 SRT 3개 구간, BALANCED와 LONG은 각각 4개 구간을 생성했다. 녹음 설정과 독립적인 FAST 기본값, 선택값 전달, 각 프리셋의 발화 종료 경계를 검증했다.
- Lite와 Full 모두 트레이 반복 검사를 포함한 해당 배포본의 실행 검사를 통과했다. Full에서 두 PP-OCR 모델과 Parakeet·Cohere 음성 인식, hdTrans 번역을 확인했다. AMD 장비에서 CUDA 실행 제공자 등록과 NVIDIA DLL 20개의 해시를 검증했다. 실제 NVIDIA GPU에서의 추론은 미검증이다.
- 두 배포본의 공통 파일이 일치했다. ZIP을 다시 읽어 전체 SHA-256과 매니페스트의 파일 목록, 크기, SHA-256을 검증했다.

| 배포본 | ZIP 크기 | 매니페스트에 기록한 파일 수 | ZIP SHA-256 |
|---|---:|---:|---|
| Lite | 475,996,797 bytes | 1,076 | `cf3e962024bced15525c0a43e3da1f7301f350f6a467ddf6e7bf678387d37dc4` |
| Full | 5,980,528,233 bytes | 1,304 | `56711d631e22d7ab5ad0ea93b7e7995862e0bb919248ac08a2a26a458b292d87` |

## 2026-11-24 pLaMo 시작 모델 선택

- MekiCopy의 실행 안내가 실제 선택한 모델을 표시한다. 같은 포트에 다른 모델이 실행 중이면 해당 서버를 교체하며, 교체 실패는 실행 실패로 처리한다.
- 번들 `HYTrans.exe`를 직접 시작해 옆 MekiCopy 폴더에 저장한 `plamo3`가 `/health`와 `/config`에 보고되는 것을 확인했다. `--model mt1.5`를 명시하면 명령줄 설정이 우선했다.
- 소스 HYTrans도 `--model` 없이 저장된 pLaMo-3 q4f16을 읽고 일본어 문장을 한국어로 번역했다. 제한된 Windows 호스트에서 브라우저 구동에 필요한 옵션은 테스트에만 적용했고, 캐시 모델과 WASM을 사용했다. Python 회귀 470개 중 466개가 통과했고 4개를 건너뛰었다.
- Lite와 Full의 실행 검사, Python을 PATH에서 뺀 런타임 검사, ZIP 무결성 및 공통 파일 일치 검증을 통과했다. 트레이 반복 검사 제외는 기존 Windows 권한 제약을 이어받았다. 기존 Full의 개인 상태 파일 5개를 복원했다.

| 배포본 | ZIP 크기 | SHA-256 |
|---|---:|---|
| Lite | 478,046,091 bytes | `032ddb325be299cc80ea7820cfc6ff3865d1a4b4529ebaeb53753646806f538a` |
| Full | 4,800,373,663 bytes | `6b7b67be62bdd6b92a70abe1da2f486a4d8b6683702b4346901a8461f3ba989b` |

- 증거는 `.cache/plamo-launch-20261124`의 `source-tests.log`, `frozen-models.log`, `release-verification.json`, `source-smoke-browser-wasm/debug_log/hytrans.log`에 있다.

## 2026-11-24 PySide6 전환과 Lite·Full 빌드

- 본체, 분리 버튼, 설정, 캡처 영역, 오버레이, 대본, 녹음, 자막 창을 PySide6로 전환했다. 홈 창 기본 크기는 534×338 논리 픽셀이며, Windows 125% 배율에서 홈·작업·설정과 최소 크기의 주요 버튼 배치를 확인했다.
- Python 회귀 465개 중 461개가 통과했고, 별도 활성화가 필요한 4개를 건너뛰었다. 이후 Qt에 Windows ICU를 사용하도록 패키징 정책을 보완하고 관련 테스트 4개를 통과했다. 소스와 실행 파일을 다시 컴파일할 필요가 없는 DLL 수집 변경은 준비된 실행 파일을 재사용해 배포물을 조립하고 스모크 테스트를 수행했다.
- 실제 MSS·GDI 캡처, hdTrans 번역과 Qt 오버레이 표시 완료 응답, FFmpeg의 16 kHz 모노 PCM 출력을 확인했다. AMD 장비의 CPU OCR에서 동일한 샘플의 첫 호출은 6.898초, 재호출은 0.014초였다. CUDA 검증은 실행 제공자 선택과 CPU 폴백 테스트로 수행했다.
- Lite·Full 스모크 테스트와 Full의 모델·hdTrans 자체 검사를 통과했다. 트레이 등록이 차단되는 Windows 세션에서 `tray-stress`를 제외했으며 두 manifest에 기록했다. Python을 PATH에서 뺀 환경의 두 실행 파일, ZIP 전체 SHA-256·파일별 크기·SHA-256·CRC, Lite·Full 공통 파일 일치를 확인했다. 기존 Full 실행 폴더의 개인 설정 5개는 ZIP 검증 뒤 복원했다.

| 배포본 | ZIP 크기 | SHA-256 |
|---|---:|---|
| Lite | 478,042,972 bytes | `d5d578b7fc36d3af3f669fd96f858f26d22988c34fd9c5de8ded6fceb49d718e` |
| Full | 4,800,370,527 bytes | `fa4f4e5cd83db80ed7bcf993f7248979cc662927925a269e90094f20fec8205a` |

- 증거는 `.cache/pyside6-release-20261124`의 `lite-final.log`, `icu-regression.log`, `lite-verified.log`, `full-final.log`, `release-verification.json`에 있다.

## 2026-11-10 영상 자막 저장·번역 순서

- HY-MT1.5 한국어 자막 작업은 `/ready`의 모델 준비 완료와 worker 연결을 확인한 뒤 음성 인식을 시작한다. 준비 중 취소·시간 초과 시 인식을 시작하지 않는다.
- 인식 직후 `.ja.srt`를 원자적으로 저장한다. 한국어 번역과 출력 저장이 모두 성공하면 일본어 파일을 삭제하며, 번역 중 취소·작업 오류·한국어 파일 저장 실패 시 일본어 파일과 기존 한국어 출력을 보존한다. 일부 번역 실패 시에는 실패 표시가 있는 한국어 출력과 완전한 일본어 원문을 함께 남긴다.
- **한국어로 번역하지 않음** 옵션은 일본어 SRT만 만들며 HYTrans 실행·준비 대기·번역 호출을 건너뛴다. 무음 영상과 인식 결과가 없는 영상도 검사했다.
- 영향 범위 Python 테스트 **71개**가 통과했다. 실제 Tk 창의 옵션 전환·실행 경로와 기본 860×700 크기의 체크박스·버튼 배치도 확인했다. 변경하지 않은 모델 추론·브라우저·의존성의 고비용 검증은 기존 결과를 재사용했다.
- Lite/Full 빌드, 실행 파일·서버·Full 모델 자체 검사를 통과했다. 기존 권한 제약으로 트레이 반복 검사만 제외하고 두 manifest에 기록했다. Lite 3,388개·Full 3,620개 파일과 ZIP 전체의 크기·SHA-256·CRC, 공통 파일 일치, 소스 fingerprint 및 의존성 일치를 확인했다.
- 배포 ZIP에 개인 설정이 없음을 확인한 뒤 Full 실행 폴더의 개인 설정 5개를 복원하고 백업 해시와 대조했다.

| 배포본 | ZIP 크기 | SHA-256 |
|---|---:|---|
| Lite | 398,188,561 bytes | `85dadb533565ec3068b67863e8988b5c2b63a06c0b3c78e7c0c587a643231ec1` |
| Full | 4,134,327,322 bytes | `890368b1ffef85de903557889aa37e8a51381598512cbc10cc95608591c2ddcb` |

- 증거: `.cache/subtitle-workflow-20261110/source-tests.log`, `lite-build.log`, `full-build.log`, `release-verification.json`, `state-restoration.json`.

## 2026-11-09 VAD 프리셋 조정

- FAST에 NyanKat-Tab `5af4ce39`의 VAD 값 14개와 확률 기반 구간 분할을 적용했다. BALANCED/LONG은 사용자가 확정한 음성 임계값 0.2/0.4, 최소 발화 0.1/0.2초, 종료 무음 0.4/0.6초, 약한 발화 종료 무음 1.5/1.2초, 앞·뒤 패딩 각 0.3/0.5초를 적용했다. LONG의 휴지점 탐색 범위는 0이다.
- 영상은 FAST를 사용한다. 녹음 후 처리와 실시간 녹음도 같은 경계 추적기를 사용하며, 가까운 구간과 겹치는 패딩을 추가로 합치던 경로를 제거했다. `short_segment_max_duration`과 `is_short`는 동작에 사용되지 않아 설정·데이터 구조·전달 코드에서 제거했다. VAD/STT 모델 캐시는 기존 공용 캐시를 유지한다.
- 영향 범위 Python 테스트 **82개**가 통과했다. 원본 NyanKat JavaScript와 **88개 사례·134,725프레임·확정 구간 880개**의 경계·강제 분할·겹침 및 FAST 상수 14개를 대조했다. 영상/녹음 종료 시 추가하는 EOF 처리는 원본 실시간 JavaScript와 구분해 검증했다.
- 실제 일본어 음성에서 FAST/BALANCED/LONG 각각 **3/4/4개** 구간을 얻었다. 48 kHz 입력을 잘게 나눈 실시간 처리와 16 kHz 일괄 처리의 경계·메타데이터·오디오가 모두 일치했다. 13초 MP4의 FFmpeg → Silero 확률 추론 → Parakeet INT8 → hdTrans → 한국어 SRT 생성도 **4개 인식·4개 번역·실패 0건**으로 통과했다.
- 변경하지 않은 OCR·브라우저 번역·의존성의 고비용 검증은 2026-11-08 결과를 재사용했다. 증거: `.cache/subtitle-vad-20261109/source-tests.json`, `nyankat-parity-result.json`, `real-vad-stream-result.json`, `subtitle-e2e/result.json`.
- 최종 Lite/Full 빌드와 실행 파일·서버·Full 모델 자체 검사를 통과했다. 기존 권한 제약으로 트레이 반복 검사만 제외해 두 manifest에 기록했다. 공통 실행 파일과 소스 fingerprint가 일치하며, Lite 3,388개·Full 3,620개 파일을 ZIP에서 모두 읽어 크기·SHA-256·CRC를 확인했다. 개인 설정 5개는 ZIP 검증 후 Full 실행 폴더에 복원하고 백업 해시와 대조했다.

| 배포본 | ZIP 크기 | SHA-256 |
|---|---:|---|
| Lite | 398,193,392 bytes | `0965daf8316dbb0b8ca7bcc173f6603131a83184c378203e56d8eedefd429c91` |
| Full | 4,134,332,177 bytes | `0c1f187c6d98f09643cf7ce63247274762e0e74152959d273869c746fb651902` |

- 빌드·배포 증거: `.cache/subtitle-vad-20261109/lite-build.log`, `full-build.log`, `release-verification.json`, `state-restoration.json`.

## 2026-11-08 호환성 재점검

대상은 `aa0090a`(2.1.4)의 의존성 갱신과 그 호출부다. Windows x64, Python 3.12.14, `requirements-build.txt`의 고정 22개 패키지를 사용했다. 패키지를 추가 업그레이드하거나 버전을 되돌리지 않았다.

### 발견 및 수정

- MT1.5 q4의 WASM 대체 실행이 `GatherBlockQuantized` 커널을 찾지 못해 초기화에 실패했다. [ONNX Runtime 공식 이슈 #33961](https://github.com/microsoft/onnxruntime/issues/33961)와 같은 현상이다. CPU에는 이미 동봉된 plain WASM 파일 쌍을 사용하고, 같은 Transformers.js를 별도 ESM URL로 불러와 먼저 초기화된 WebGPU 런타임과 분리했다. 추가 번들은 필요하지 않다. 모델 캐시도 새 환경에 다시 연결하며 worker 해시를 갱신했다.
- 로컬 worker 문서에 COOP/COEP 헤더가 없어 WASM이 단일 스레드로 실행됐다. `/worker.html` 응답에만 격리 헤더를 추가했다. 실제 브라우저에서 `crossOriginIsolated=true`, SharedArrayBuffer 사용 가능, CPU 3스레드를 확인했다. TranslatorAPI 문서는 영향을 받지 않는다.
- 트레이의 `NOTIFYICONDATAW`가 중간 필드에서 끝나 잘못된 크기(Windows x64 296 bytes)를 전달하고 있었다. [Windows SDK의 전체 구조체](https://learn.microsoft.com/en-us/windows/win32/api/shellapi/ns-shellapi-notifyicondataw)에 맞게 976 bytes로 교정하고 Shell 호출 시그니처와 실제 WinError 기록을 보강했다.
- 제한된 환경에서도 빌드 스크립트를 임시 수정하지 않도록 `-SkipTrayStressTest`를 추가했다. 제외한 검사 이름을 manifest의 `skippedSmokeTests`에 남기고, Full이 Lite를 재사용할 때도 보존한다.
- EXE 검사 실행이 Windows 셸 경유 시작에서 멈추는 현상을 확인해 직접 프로세스를 시작하도록 수정했다. Windows PowerShell 5.1에서 빈 값·공백·따옴표·역슬래시·Unicode 등 13개 인자의 정확한 전달, 종료 코드, 실제 staged EXE 자체검사·HYTrans 상태 확인과 정상 종료를 검증했다.
- ZIP 체크섬은 `Get-FileHash` cmdlet의 로드 여부에 의존하지 않도록 .NET의 스트리밍 SHA-256으로 계산한다. Lite는 모든 EXE 검사 완료 후 패키징 단계만 이 수정으로 마무리했으며, 실행 파일을 다시 컴파일하지 않고 최종 manifest와 ZIP을 갱신했다.

### 실제 실행 및 회귀 검증

- Python 고유 **409개**를 검증했다. 일반 검사 405개 통과, opt-in 네이티브 검사 4개는 전체 실행에서 skip 후 실제 hdTrans DLL로 별도 실행해 모두 통과했다. 최종 변경의 영향 범위 79개도 통과했다. Tk 경로 검사 3개는 ASCII 임시 경로로 분리 실행했고, 전체 테스트 ID의 누락·중복이 없음을 확인했다. JavaScript worker는 **20/20** 통과했다. `pip check`에서 충돌이 없었다.
- 실제 WebGPU(AMD gcn-5), Transformers.js 4.3.2 / ONNX Runtime Web 1.31.1로 두 문장을 한국어로 번역했다. TranslatorAPI도 새 프로필에서 모델 설치·두 문장 번역·정상 종료까지 통과했다.
- 실제 WebGPU pipeline을 생성·해제한 뒤 실패를 주입하고 CPU로 전환했다. 새 WASM 런타임으로 q4 모델을 불러와 `こんにちは。`를 `안녕하세요.`로 번역했다. CPU 3스레드에서 66.77초로 기본 120초 제한 안에 완료했고 EOS와 정상 종료를 확인했다. 단일 스레드 검사는 120초 제한에 실패했으며, 제품의 번역 제한 시간은 늘리지 않았다.
- FastAPI 0.162.1 / Pydantic 2.14.3 / Uvicorn 0.54.0의 실제 HTTP·WebSocket 통신에서 UTF-8 번역 왕복, 잘못된 입력 422·빈 입력 400, WASM HEAD·Range 206, worker 연결 해제를 확인했다. 이 통신 검사에서는 worker의 번역 응답만 가상으로 제공했으며 위 모델 실추론과 구분한다.
- hdTrans 0.9.3 실제 DLL의 반복 UTF-8 번역·문맥·작업 경계·사용자 사전 오류/재적용·동시 요청 4개 검사를 통과했다. sherpa-onnx 2.0.1의 실제 Parakeet·ReazonSpeech 샘플 디코딩과 Silero VAD도 통과했다. 동일한 고정 의존성에서 얻은 기존 CPU OCR의 일본어 실추론·세 ONNX 세션 검증 결과는 재사용했다.
- 13초 일본어 샘플 음성으로 MP4를 만들고 실제 FFmpeg/FFprobe → Silero VAD → Parakeet INT8 → hdTrans → 한국어 SRT 생성까지 실행했다. 4구간 인식·4개 번역·실패 0건이며 자막 순서·시간 범위·UTF-8 BOM 저장을 확인했다. 이는 기능 검사이며 인식·번역 품질 벤치마크는 아니다.

### 환경과 검증 범위

- 이 호스트의 RAM은 약 5.9 GiB로 README의 최소 8GB보다 작다. 모델 초기화와 CPU 추론 속도는 일반 PC의 성능 기준으로 해석하지 않는다.
- 현재 Explorer는 존재한다. 테스트 프로세스가 Low 무결성(RID 4096), Explorer가 Medium(RID 8192)이어서 실제 `Shell_NotifyIconW` 호출이 `ERROR_ACCESS_DENIED(5)`로 거부된다. 따라서 트레이 반복 검사는 실행 환경 제약으로 제외하며, ABI·오류 처리 회귀 검사는 통과했다.
- 브라우저 검증 harness에만 쓰기 가능한 TEMP와 `--no-sandbox`를 적용했다. 제품의 브라우저 실행 옵션은 바꾸지 않았다. 일반 데스크톱 권한에서의 트레이 스트레스, NVIDIA CUDA 실추론, 실제 시스템 소리 녹음과 장시간 연속 사용은 이번 검사에 포함하지 않았다.
- 증거: `.cache/compat-audit-20261108/source-tests-final-summary.json`, `source-tests-final-affected.json`, `worker-tests.log`, `process-launch-verification.json`, `tray-*-probe.json`, `subtitle-e2e/`; `.cache/browser-review-20261108/*-result.json`; `.cache/review-20261108/native-compatibility.json`, `python-compat/transport.json`, `ocr.log`.

### 최종 Lite / Full 배포본

| 배포본 | ZIP 크기 | SHA-256 |
|---|---:|---|
| Lite | 383,968,244 bytes | `1e6982e642d18cded31991d64e0b52adb8a74c2f7a6534778c945400aa1a6685` |
| Full | 4,120,107,013 bytes | `b4d843815cfca847421095d2213bf882bb686d26c0051b617381c8eb67f8cff2` |

- Lite의 EXE 런타임·UI·분리 버튼·생존 검사, HYTrans 로컬/TranslatorAPI 및 표시기·녹음 엔진 서버 검사를 통과했다. Full은 Lite 실행 파일을 재사용했고 hdTrans 및 Parakeet/ReazonSpeech INT8·FP32 모델 자체 검사도 통과했다. 두 manifest 모두 `skippedSmokeTests: ["tray-stress"]`를 기록한다.
- 최종 Full EXE의 실제 HTTP `/translate` 요청으로 `今日はいい天気ですね。` → `오늘은 좋은 날씨군요.`를 확인했다. 같은 EXE에서 worker 격리 헤더와 CPU용 쿼리 URL의 원본 번들 일치도 확인하고 정상 종료했다.
- Lite 3,382개·Full 3,614개 파일과 manifest 자체를 두 ZIP에서 모두 읽어 크기·SHA-256·CRC를 대조했다. 중복·누락·예상하지 않은 파일이 없었다. ZIP의 디렉터리 항목은 파일 개수와 구분했다. Lite/Full 공통 파일 일치, 선택 페이로드의 포함/제외, 최종 소스와 설치 의존성 일치도 확인했다.
- 두 배포본의 `sourceFingerprint`는 `e3b011c716aa5d040f645b6f4d365facdaf6309035d4d85c959cebaad69ff366`이다. ZIP 검증 후 개인 설정 5개를 로컬 Full 실행 폴더에 복원하고 원래 해시와 일치함을 확인했다. 개인 설정은 배포 ZIP에 포함되지 않는다.
- 증거: `.cache/compat-audit-20261108/lite-build.log`, `lite-package-complete.log`, `full-build.log`, `release-verification.json`, `frozen-transport.json`, `state-restoration.json`.

## 2026-11-07 갱신 검증

검증일: 2026-11-07~08. Windows x64, Python 3.12.14 (`.build-python`), Windows PowerShell 5.1.

### 갱신 내역

- hdTrans **0.9.3**(2026-11-06 릴리스, 소스 커밋 `dd8375644bb8f6578d3468d7ebc37bc3fb696982`, 기본 사전 **0.9.3+5fa3c580a6fe**)으로 갱신했다. C API 9개 심볼의 시그니처가 같아 백엔드 수정은 필요 없었고, 실제 DLL로 번역·문맥·사용자 사전·재적용을 확인했다. 라이선스가 MPL-2.0에서 **AGPL-3.0-only**로 바뀌어 원문 LICENSE·NOTICE·제3자 고지와 대응 소스를 배포본에 보존하고 문서의 고지도 갱신했다.
- Transformers.js **4.3.2**, ONNX Runtime Web/WASM **1.31.1**, ONNX Runtime/GPU **1.31.1**, sherpa-onnx **2.0.1**, FastAPI **0.162.1**, Pydantic **2.14.3**, Typer **0.28.0**, huggingface-hub **2.4.0**, pip **26.3**으로 갱신했다. PyInstaller 6.22.3, meikiocr 0.3.5, Pillow 13.0.0, NumPy 2.5.4, OpenCV headless 5.0.0.93, Uvicorn 0.54.0, soundcard 0.4.6, MagPie 0.13.0, FFmpeg 9.0.2는 이미 최신이라 유지했다.
- GPU CUDA/cuDNN DLL은 `assets/gpu_runtime_manifest.json`의 검증된 7개 패키지·27개 파일(1,166,225,776 bytes)을 그대로 고정했다. `requirements-build.txt`에 nvidia 패키지 7종을 명시해 eager 업그레이드로 인한 드리프트를 막았다.
- Transformers.js는 공식 태그 4.3.2 소스에서 `onnxruntime-web`/`onnxruntime-node`를 1.31.1로 고정해 재생성했고, 동일 파이프라인으로 4.3.1을 재빌드해 기존 산출물과 바이트 단위로 일치함을 확인해 등가성을 검증했다.

### 검증 결과

- Python **403개** 테스트 통과(4 skip), JavaScript worker **15/15** 통과. `pip check` 이상 없음.
- dependency probe: 고정 22개 버전 일치, ONNX Runtime provider `Tensorrt/CUDA/CPU`, nvidia.cu13·nvidia.cudnn import, sherpa-onnx `from_nemo_ctc`, Tk 확인.
- GPU manifest 7패키지·27파일의 크기·SHA-256이 설치본과 일치했고, `stage_optional_runtime` 복제본에 `validate_gpu_runtime`을 적용해 Full 스테이징 통과를 확인했다.
- 실제 hdTrans 0.9.3 DLL: UTF-8 번역, 문맥 켜기/끄기·수동 초기화·작업 경계, 복수 사용자 사전 오류 진단·재적용, 동시 요청 등 네이티브 통합 테스트 **4/4** 통과. 빌드된 Full의 설치본(`MekiCopy-Full/HYTrans/hdtrans/installations/0.9.3-windows-x64`)으로 검증했다.
- Lite: EXE 자체검사(런타임·UI·분리 버튼·분리 생존)와 HYTrans(로컬 WASM·TranslatorAPI), MekiDisplay, MekiAudioCapture, MekiScript의 서버 상태 검사를 통과했다. 이번 호스트에는 대화형 Windows 셸(explorer.exe)이 없어 **트레이 스트레스 자체검사 1건만 실행하지 못했다**(환경 제한, 코드 문제 아님).
- Full: Lite 실행 파일을 재사용했고 `verify-parity`로 Lite/Full 공통 파일의 내용·목록 일치를 확인했다. HYTrans hdTrans 네이티브·모델 자체검사와 서버 상태 검사를 통과했다.

### 배포본

- Lite ZIP: **379,662,260 bytes**, SHA-256 `f9d69e2a1a5fec1c4a265c2fc6a49c39f557a616c7434d17bd39202898ccb8ab`. manifest 기준 **3,207개** 파일(ZIP 내 3,208개, build-manifest.json 포함).
- Full ZIP: **4,115,801,615 bytes**, SHA-256 `eb79433d9c7ea70d5cc31a3759aeb3fe90b238a0bd5fddd6728d66dcce400ed9`. manifest 기준 **3,439개** 파일(ZIP 내 3,440개).
- 두 ZIP 모두 내부 파일 크기·SHA-256을 build manifest와 대조했고 ZIP CRC 검사가 통과했다. Full에서 hdTrans 0.9.3 DLL·사전·AGPL LICENSE/NOTICE·제3자 고지·대응 소스·예제 3종, GPU DLL 20개, FFmpeg 4파일, MagPie, OCR·STT·VAD·HY-MT1.5 모델을 확인했고, Lite에는 해당 선택 페이로드가 없음을 확인했다.
- 개인 설정 5개(`settings.cfg`, `translation_api.json`, `realtime_ocr_state.json`, `detached_button_region.json`, `.state_migration_v2`)는 빌드 전에 백업해 Full 실행 폴더에 복원하고 해시를 확인했다. 배포 ZIP에는 포함되지 않는다.
- 증거: `.cache/refresh-20261107/lite-build.log`, `full-build.log`, `source-tests.log`, `node-tests.log`, `release-verification.json`, `previous-state/`.

### 빌드 환경 예외

- 이 호스트에는 대화형 Windows 셸이 없어 트레이 스트레스 자체검사 1건을 건너뛰는 임시 환경 변수 분기를 적용해 빌드했고, 빌드 후 `build_mekicopy.ps1`은 원래 내용으로 되돌렸다. 게시된 build manifest의 `sourceFingerprint`는 그 임시 분기가 포함된 빌드 시점 스크립트 기준이다. 일반 데스크톱에서 다시 빌드하면 전체 EXE 자체검사가 실행된다.

## 2026-10-31 추가 검증

- HyTrans의 대용량 Chromium 캐시 복사를 제거하고 로딩 단계 표시·정체 시간 제한을 검증했다. Translator API의 모델 준비 정체 시 브라우저 창으로 전환하는 복구도 검증했다.
- hdTrans **0.7.6**, 기본 사전 **0.7.6+93be691cfbd6**으로 갱신했다. 실제 DLL로 UTF-8 번역, 명시적 문맥 전달·초기화·작업 전환, 사용자 사전 진단·재적용, 동시 요청과 Tk 오버레이 표시를 확인했다. 공식 MPL-2.0 LICENSE·NOTICE·제3자 고지·대응 소스를 포함한다.
- Python **403개**, JavaScript **15개** 회귀 검증을 완료했다. 최종 Full EXE의 HyTrans(WebGPU)·Translator API·hdTrans 모두 실제 일본어→한국어 번역에 성공했다.
- Full ZIP **4,115,474,366 bytes**, 내부 **3,613개** 파일의 크기·SHA-256과 소스 fingerprint를 확인했다. 개인 설정 5개는 ZIP 검증 후 실행 폴더에 복원했다.
- 증거: `.cache/hytrans-loading-fix/full-hdtrans076-build.log`, `hdtrans076-source-tests.log`, `hdtrans076-native-final.log`, `frozen-browser-verification.json`, `release-verification.json`. 네이티브 검사 4개는 테스트 환경 경로를 바로잡은 뒤 별도로 재실행해 통과했다.

## 2026-10-23 검증 기록

검증일: 2026-10-23. Windows x64, Python 3.12.14.

## 소스·구성요소

- Python 전체 테스트 **399개 통과**, JavaScript worker **13개 통과**. `pip check`에서 의존성 충돌 없음.
- 실제 hdTrans 0.4.4 DLL: UTF-8 반복 번역, 문맥 초기화·작업 경계, 사용자 사전 오류·재로드, 동시 요청, 실제 Tk 오버레이 표시 완료·취소를 검증했다.
- GPU: 공식 PyPI wheel 7개(1,166,225,776 bytes)의 실제 다운로드, 압축·DLL·라이선스 해시, 원자 설치를 검증했다. 네트워크 호출을 실패시키는 조건에서 설치 캐시 재사용을 확인했고, 다운로드한 DLL 20개를 실제 Windows 로더로 불러왔다.
- FFmpeg/FFprobe 9.0.2: 공식 ZIP·개별 파일 해시, 버전, 합성 WAV의 스트림 검사·오디오 추출을 확인했다. 다운로드 취소·동시 설치·오프라인 재사용·손상 복구·게시 실패 회귀 테스트를 포함한다.
- Lite는 NVIDIA CUDA/cuDNN 및 FFmpeg를 최초 사용 시 준비한다. 사용 가능한 NVIDIA 드라이버·장치가 없는 경우 GPU 파일을 다운로드하지 않으며 GPU 준비 실패 시 CPU OCR을 사용한다.
- GPU 다운로드·압축 해제·잠금 대기의 실시간 OCR 취소, 분리 버튼의 진행 표시, 강제 종료 후 임시 다운로드 정리를 검증했다.
- UI 작업·서버 입력·설정·경로·번역 큐·모델 저장·자막 취소·배포 재사용 조건의 회귀 검사를 포함한다.
- 의존성 목록과 출처·해시는 [빌드 안내](BUILDING.md), `requirements-build.txt`, `assets/*manifest.json`에 있다.

## 배포본

- Lite·Full 빌드와 EXE 자체 검사·서버 상태 검사가 통과했다. Full은 검증된 Lite 실행 파일을 재사용했고 공통 파일의 일치를 확인했다.
- Lite ZIP: **382,911,374 bytes**. 기존 1,622,546,277 bytes에서 **76.40% 감소**.
- Full ZIP: **4,113,484,506 bytes**. GPU·FFmpeg·모델·hdTrans·MagPie를 포함한다.
- ZIP 자체 SHA-256 및 내부 전체 파일의 크기·SHA-256을 manifest와 대조했다. Lite 3,382개, Full 3,612개 파일 모두 일치했다. 중복·누락·예상하지 않은 파일이 없고 소스 fingerprint·설치 의존성이 빌드 환경과 일치한다.
- 기존 개인 설정 4개는 배포 ZIP 검사 후 로컬 Full 실행 폴더에 복원하고 해시를 확인했다. 배포 ZIP에는 개인 설정을 넣지 않았다.

## 재현

```powershell
$hdTransActive = (Get-Content -Raw '.cache/hdtrans/full/active.json' | ConvertFrom-Json).installation
$env:HYTRANS_NATIVE_TEST_INSTALLATION = (Resolve-Path (Join-Path '.cache/hdtrans/full/installations' $hdTransActive)).Path
.\.build-python\Scripts\python.exe -m unittest discover -s tests -v
node --test tests/test_*.mjs
```

## 증거 파일

- `.cache/refactor/source-tests.log`
- `.cache/refactor/worker-tests.log`
- `.cache/refactor/gpu-first-use.log`
- `.cache/refactor/gpu-native-load.log`
- `.cache/refactor/lite-build.log`
- `.cache/refactor/full-build.log`
- `.cache/refactor/release-verification.json`

## 검증 범위

실제 NVIDIA GPU 추론, 사용자 API 키를 사용하는 클라우드 번역, 브라우저 모델의 전체 번역, 장시간 게임 화면·실제 루프백 발화 시험은 별도 사용 환경 검증이 필요하다. GPU DLL 로드는 실제 GPU 추론 성공과 구분한다. 이미 진행 중인 네이티브 번역·HTTP 요청은 완료 또는 요청 제한 시간까지 정리한 뒤 취소 결과를 반영한다.