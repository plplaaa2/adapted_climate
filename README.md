# Adaptive Floor Heating Climate

[English](README.en.md) · [변경 내역](CHANGELOG.md)

[![HACS](https://img.shields.io/badge/HACS-Custom-41BDF5.svg?style=for-the-badge)](https://github.com/hacs/integration)
![version](https://img.shields.io/badge/version-v1.4.1-blue.svg?style=for-the-badge)
[![Ko-fi](https://img.shields.io/badge/Ko--fi-Support%20Me-F16061.svg?style=for-the-badge&logo=ko-fi)](https://ko-fi.com/plplaaa2)

Home Assistant용 학습형 바닥난방 Climate 커스텀 통합입니다. 실내 온도 센서와 난방 스위치 또는 기존 온도조절기를 연결해 기본 온도 제어를 제공하며, 운전 이력을 학습해 AUTO 모드에서 난방 시작과 정지를 보조합니다.

> [!IMPORTANT]
> **실험용:** 이 통합 구성요소는 개별 보일러에서만 실험 된 구성요소입니다.
> 
> 개별 보일러 외에 확실한 동작에 대한 보장을 하지 않으며 설치 및 사용에 관한 책임은 사용자에게 있습니다.
>



## 주요 기능

- **학습 기반 예측 제어:** 난방 가동시간과 정지 후 잔열을 학습해 AUTO 모드의 난방 시작과 정지를 보조합니다.
- **다양한 난방 구성:** 난방 스위치 한 개, 여러 스위치를 함께 제어하는 통합 멀티룸, 기존 온도조절기를 지원합니다.
- **재실·외출 프리셋:** HOME과 AWAY에 각각 설정한 목표온도를 전환할 수 있습니다.
- **운전 및 학습 분석:** 사이드바에서 난방 상태, 공통 난방·냉각 곡선, 온도 이력과 실제 예측 결과를 확인합니다.
- **절약 설정:** 예측 모드와 출근일·휴일 아침 절약, 일출·일몰 기준 일출 절약을 선택할 수 있습니다. 적용에는 각각의 학습 근거가 필요합니다.
- **선택 센서 활용:** 외기 온도와 날씨 엔티티를 연결해 외기 보정과 일출 관련 학습에 사용할 수 있습니다.
- **운전 보호:** 최소 ON/OFF 시간, 최대 연속 가동시간과 센서·난방기 상태에 따른 보호 기능을 제공합니다.

## 설치

[![Home Assistant에서 저장소 열기](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=plplaaa2&repository=adapted_climate&category=integration)

1. 위 버튼을 사용하거나 [GitHub 저장소](https://github.com/plplaaa2/adapted_climate)를 HACS 사용자 지정 저장소에 **통합** 유형으로 추가한 뒤 설치합니다. 수동 설치 시 `custom_components/adaptive_floor_heating/`을 Home Assistant 설정 디렉터리의 `custom_components/`에 복사합니다.
2. Home Assistant를 재시작합니다.

## 설정

1. **설정 → 기기 및 서비스 → 통합 추가**에서 **Adaptive Floor Heating Climate**를 선택합니다.
2. **스위치형** 또는 **Climate형**을 선택합니다. 스위치형은 단독 또는 통합 멀티룸을 선택하고 스위치와 실내 온도 센서를 연결합니다. Climate형은 온도조절기 한 대와 실내 온도 센서를 연결하고 목표온도 하한과 상한을 입력합니다.
3. 시작·정지 편차, 최소 ON/OFF 시간, HOME/AWAY 온도를 설정합니다. 선택 센서에서 외기 온도와 일출 학습용 날씨 엔티티를 지정할 수 있습니다.

센서와 기기 요구 사항은 [초기 설정 가이드](docs/setup.md)를 참고하세요.

장시간 난방 후 재가동이 너무 늦다면 [초기 설정 가이드](docs/setup.md)에서 **최소 정지 시간 배율**을 확인하세요. 기본값은 2배이며 0~3배까지 조절할 수 있습니다.

## 첫 운전

**OFF**에서 실내온도와 실제 난방 정지를 확인하세요. **HEAT**에서 난방이 켜지고 꺼지는지 확인한 뒤 **AUTO**로 바꾸세요. 처음에는 기본 온도 제어로 운전하며, 예측 정지에는 유효한 기록이 최소 3회 필요합니다.

최소 가동·대기시간 때문에 바로 켜지거나 꺼지지 않을 수 있습니다. Climate형은 정지 요청 시 기존 온도조절기의 설정을 하한으로 낮추므로 실제 난방이 멈췄는지 확인하세요.

## 사용자 가이드

[빠른 시작](docs/README.md) · [초기 설정](docs/setup.md) · [운전과 학습](docs/operation.md) · [문제 해결](docs/troubleshooting.md) · [유지 관리](docs/maintenance.md)

## 개발 테스트

Hassfest는 비공개 저장소에서도 실행하며, HACS 검증은 공개 저장소에서 실행합니다. 이 저장소에는 라이선스가 없어 HACS의 `license` 검사만 제외합니다.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-test.txt
.\.venv\Scripts\python.exe -m unittest discover -s tests/components/adaptive_floor_heating -p "test_*.py" -v
```
