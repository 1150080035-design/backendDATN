"""Worker thực thi SimulationRun trên SQL Server với Fencing Token & Heartbeat độc lập (Spec.md §9.4)."""
import threading
import uuid
from datetime import datetime, timedelta, timezone as dt_timezone

from django.db import connection, connections, transaction

from core.models import SimulationRun
from core.services import controllers

STALE_HEARTBEAT_SECONDS = 120
HEARTBEAT_INTERVAL_SECONDS = 5.0


def _db_utc_now():
    """Lấy giờ UTC trực tiếp từ SQL Server (tránh lệch đồng hồ máy)."""
    with connection.cursor() as cur:
        cur.execute('SELECT SYSUTCDATETIME()')
        row = cur.fetchone()
    dt = row[0]
    if isinstance(dt, datetime) and dt.tzinfo is None:
        return dt.replace(tzinfo=dt_timezone.utc)
    return dt


def sweep_stale_runs(stale_seconds=STALE_HEARTBEAT_SECONDS):
    """Đánh dấu các run Running quá hạn heartbeat thành Failed bằng conditional UPDATE."""
    now_db = _db_utc_now()
    cutoff = now_db - timedelta(seconds=stale_seconds)
    return SimulationRun.objects.filter(
        status='Running',
        heartbeat_at__lt=cutoff,
    ).update(
        status='Failed',
        error_code='WORKER_LOST',
        error_message='Worker quá hạn heartbeat.',
        finished_at=now_db,
        claim_token=None,
    )


def claim_next_run(worker_id):
    """Atomic conditional UPDATE để nhận một run Pending. Trả về (run_id, claim_token) hoặc None."""
    candidate_id = (
        SimulationRun.objects.filter(status='Pending')
        .order_by('created_at', 'id')
        .values_list('id', flat=True)
        .first()
    )
    if candidate_id is None:
        return None

    token = uuid.uuid4()
    now_db = _db_utc_now()
    updated = SimulationRun.objects.filter(
        id=candidate_id,
        status='Pending',
    ).update(
        status='Running',
        claim_token=token,
        worker_id=worker_id,
        started_at=now_db,
        heartbeat_at=now_db,
    )
    if updated == 1:
        return candidate_id, token
    return None


def send_heartbeat(run_id, claim_token):
    """Gia hạn heartbeat bằng conditional UPDATE. Trả về True nếu còn quyền sở hữu."""
    now_db = _db_utc_now()
    updated = SimulationRun.objects.filter(
        id=run_id,
        status='Running',
        claim_token=claim_token,
    ).update(heartbeat_at=now_db)
    return updated == 1


def finalize_run(run_id, claim_token, status_val, result=None, error_code='', error_message='', error_details=None, stale_seconds=STALE_HEARTBEAT_SECONDS):
    """Commit kết quả cuối bằng transaction conditional UPDATE (chỉ chủ sở hữu hợp lệ)."""
    now_db = _db_utc_now()
    cutoff = now_db - timedelta(seconds=stale_seconds)
    with transaction.atomic():
        updated = SimulationRun.objects.filter(
            id=run_id,
            status='Running',
            claim_token=claim_token,
            heartbeat_at__gte=cutoff,
        ).update(
            status=status_val,
            result=result,
            error_code=error_code,
            error_message=error_message,
            error_details=error_details,
            finished_at=now_db,
            claim_token=None,
        )
    return updated == 1


def _heartbeat_loop(run_id, claim_token, stop_event, lost_event):
    """Thread heartbeat chạy độc lập mỗi 5 giây trên DB connection riêng."""
    try:
        while not stop_event.wait(HEARTBEAT_INTERVAL_SECONDS):
            try:
                still_owner = send_heartbeat(run_id, claim_token)
                if not still_owner:
                    lost_event.set()
                    break
            except Exception:
                # Lỗi DB tạm thời: thử lại ở chu kỳ tiếp theo, không tự coi hoàn thành
                continue
    finally:
        connections.close_all()


def execute_claimed_run(run_id, claim_token, ml_ranker=None):
    """Chạy mô phỏng cho run đã claim và finalize nguyên tử."""
    run = SimulationRun.objects.get(id=run_id)
    stop_event = threading.Event()
    lost_event = threading.Event()
    hb_thread = threading.Thread(
        target=_heartbeat_loop,
        args=(run_id, claim_token, stop_event, lost_event),
        daemon=True,
    )
    hb_thread.start()

    try:
        ranker = ml_ranker
        if run.strategy == 'ml_assisted_mpc' and ranker is None:
            from core.services import ml_surrogate
            ranker = ml_surrogate.make_ml_ranker(
                run.topology_hash,
                run.snapshot.get('dt_seconds', 60),
                run.snapshot.get('config', {}).get('objective_weights'),
            )
        sim_out = controllers.run_strategy(
            run.snapshot,
            strategy=run.strategy,
            ml_ranker=ranker,
            should_abort=lost_event.is_set,
        )
        if lost_event.is_set():
            return False
        result_payload = {
            'frames': sim_out['frames'],
            'metrics': sim_out['metrics'],
            'ml': sim_out['ml'],
        }
        return finalize_run(run_id, claim_token, 'Completed', result=result_payload)
    except Exception as exc:
        if lost_event.is_set():
            return False
        return finalize_run(
            run_id,
            claim_token,
            'Failed',
            result=None,
            error_code='ENGINE_ERROR',
            error_message=str(exc)[:500],
            error_details={'run_id': run_id},
        )
    finally:
        stop_event.set()
        hb_thread.join(timeout=2.0)


def process_one_run(worker_id='worker-1', ml_ranker=None):
    """Claim và thực thi 1 job nếu có. Trả về run_id hoặc None."""
    claimed = claim_next_run(worker_id)
    if not claimed:
        return None
    run_id, token = claimed
    execute_claimed_run(run_id, token, ml_ranker=ml_ranker)
    return run_id
