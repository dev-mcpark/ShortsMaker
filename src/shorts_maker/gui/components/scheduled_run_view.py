"""User-facing explanations of saved schedule stop states."""


def pending_review_label(has_upload: bool) -> str:
    return '비공개 업로드 완료 · 완성본 채택 대기' if has_upload else '각본·장면 검토 대기'


STOP_GUIDANCE = {
    'source_unavailable': ('RSS 피드를 읽지 못함',
                           '소재·출처에서 RSS 주소를 확인하고, 제작 작업실의 무료 RSS 기사 조회로 확인하세요.'),
    'scoring_failed': ('소재 점수화 결과 확인 필요',
                       '보관된 점수화 응답과 OpenAI 예약 기록을 먼저 대조하세요.'),
    'analysis_failed': ('기사 본문 분석 결과 확인 필요',
                        '기사 원문과 보관된 분석 응답, OpenAI 예약 기록을 먼저 확인하세요.'),
    'planning_failed': ('대본 기획 중단',
                        '제작 작업실에서 저장된 작업 초안과 모델 검토 기록을 확인하세요.'),
    'music_selection_required': ('배경음악 선택 필요',
                                 '현재 회차 상태·연결에서 작성 초안을 열고 곡이나 무음 설정을 저장하세요.'),
    'music_missing': ('사용 가능한 배경음악 없음',
                      '사용 권한이 기록된 음원과 제작 설정의 음악 선택을 확인하세요.'),
    'google_budget_exceeded': ('Google 예산 확인 필요',
                               '제작 설정의 Google 예산·예약 현황에서 이번 달 기준과 잔여액을 확인하세요.'),
    'openai_budget_exceeded': ('OpenAI 예산 확인 필요',
                               '제작 설정의 OpenAI 예산·예약 현황에서 이번 달 기준과 잔여액을 확인하세요.'),
    'visual_cost_cap_exceeded': ('영상 재료 예상 비용이 상한 초과',
                                 '승인된 첫 프레임과 장면 영상 중 재사용할 재료를 먼저 확인하세요.'),
    'provider_limit': ('공급자 요청 한도 도달',
                       '공급자 제한 상태와 이미 예약한 요청의 결과를 먼저 확인하세요.'),
    'model_migration_required': ('기획 모델 확인 필요',
                                  '저장된 원래 대본과 응답을 확인하고 대체 모델의 사용 가능 여부를 대조하세요.'),
    'billing_disabled': ('공급자 결제 상태 확인 필요',
                         '연결한 프로젝트의 결제 상태와 기존 요청 기록을 확인하세요.'),
    'veo_result_unverified': ('Veo 원본 결과 확인 필요',
                              '요청 기록, 공급자 결과와 저장된 장면 파일을 먼저 대조하세요.'),
    'run_in_progress': ('실행 중 또는 결과 확인 필요',
                        '중단된 실행이라면 요청 기록과 저장된 결과를 먼저 대조하세요.'),
    'rendered_failed': ('편집 이후 결과 확인 필요',
                        '저장된 파일을 재생하고 품질 검사와 YouTube 업로드 기록을 대조하세요.'),
    'paid_production_disabled': ('API 사용 설정 확인 필요',
                                 '제작 설정에서 실행 모드와 비용 한도를 확인하세요.'),
    'duplicate_url': ('이미 처리한 기사 주소',
                      '실행 이력에서 같은 기사로 저장한 대본이나 검토본을 확인하세요.'),
    'error_paused': ('실행 오류로 일시정지',
                     '회차 결과와 비용 예약 기록을 확인한 뒤 계속할 수 있는 단계를 판단하세요.'),
    'failed': ('제작 결과 확인 필요',
               '저장된 결과와 회차 실행 기록에서 중단된 단계를 확인하세요.'),
}
