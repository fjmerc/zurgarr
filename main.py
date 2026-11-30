from base import *
from utils.logger import *
from version import version_label
import plex_debrid_ as p
import zurg as z
from rclone import rclone
from utils import duplicate_cleanup
from utils import auto_update
from utils.processes import shutdown_all_processes, start_process_monitor
from utils import notifications
from utils import history
from utils import recovery
from utils import attempt_ledger
from utils import blocklist
from utils import blackhole
from utils import ffprobe_monitor
from utils import status_server
from utils.config_validator import run_validation
from utils.config_reload import handle_sighup
from utils.task_scheduler import scheduler


def shutdown(signum, frame):
    logger = get_logger()
    logger.info("Shutdown signal received. Cleaning up...")

    # Signal any in-flight debrid_health rescue poll loop to abort BEFORE
    # asking the scheduler to stop — otherwise scheduler.stop()'s 15s join
    # window can race a 60s × N-rescue blocking sweep.
    try:
        from utils.debrid_health import request_stop as _dh_stop
        _dh_stop()
    except Exception:
        pass

    scheduler.stop()
    shutdown_all_processes(logger)

    for mount_point in os.listdir('/data'):
        full_path = os.path.join('/data', mount_point)
        try:
            # ismount raises OSError (ENOTCONN) on a dead FUSE mount — that
            # still needs unmounting, so treat the error as "is a mount".
            needs_umount = os.path.ismount(full_path)
        except OSError:
            needs_umount = True
        if needs_umount:
            logger.info(f"Unmounting {full_path}...")
            umount = subprocess.run(['umount', full_path], capture_output=True, text=True)
            if umount.returncode != 0:
                umount = subprocess.run(['umount', '-l', full_path], capture_output=True, text=True)
            if umount.returncode == 0:
                logger.info(f"Successfully unmounted {full_path}")
            else:
                logger.error(f"Failed to unmount {full_path}: {umount.stderr.strip()}")

    # Best-effort shutdown notification after critical cleanup
    t = threading.Thread(target=notifications.notify,
                         args=('shutdown', 'Zurgarr Shutting Down', 'Shutdown complete'))
    t.daemon = True
    t.start()
    t.join(timeout=5)

    sys.exit(0)

def main():
    logger = get_logger()

    version = version_label()

    banner = (
        "\n"
        "============================================================\n"
        f"  Zurgarr v{version}\n"
        "============================================================\n"
    )

    logger.info(banner)

    # Before any network use: a homelab resolver drops a few lookups under
    # bursts ("Try again"); retry those instead of failing the request.
    from utils.network import install_dns_retry
    install_dns_retry()

    # Clear heartbeat entries surviving a `docker restart` — a worker that
    # legitimately doesn't start this boot must not inherit a ghost entry.
    # BEFORE run_validation(): a wedge anywhere later in startup must not
    # leave the previous run's entries aging toward a restart storm.
    from utils import heartbeat
    heartbeat.reset()
    # Same reason: the previous run's boot record and mount markers survive
    # `docker restart`.  Record what starts now (fixed until the next
    # container start) for healthcheck.py — see utils/boot_layout.
    from utils import boot_layout
    boot_layout.mark_booted()   # mount names/instances are fixed from here
    boot_layout.clear()
    boot_layout.reset_markers()
    try:
        boot_layout.record()
    except Exception as e:
        boot_layout.clear()   # healthcheck falls back to the live settings
        logger.warning(f"Could not record the boot layout for the healthcheck: {e}")

    if ENV_FILE_FILLED_KEYS:
        logger.info(
            f"Applied {len(ENV_FILE_FILLED_KEYS)} setting(s) from /config/.env over blank "
            f"container values: {', '.join(sorted(ENV_FILE_FILLED_KEYS))}"
        )

    if not run_validation():
        sys.exit(1)

    status_server.setup()
    status_server.status_data.add_event('main', f'Zurgarr v{version} starting')

    history.init()
    recovery.init()
    attempt_ledger.init()
    blocklist.init()
    notifications.init()
    notifications.notify('startup', 'Zurgarr Started', f'Version {version}')

    if str(ZURG).lower() == 'true':
        if not (RDAPIKEY or ADAPIKEY):
            raise MissingAPIKeyException()

        try:
            z.setup.zurg_setup()
            z_updater = z.update.ZurgUpdate()
            z_updater.auto_update('Zurg', str(ZURGUPDATE).lower() == 'true')
        except Exception as e:
            logger.error(f"Error in Zurg setup: {e}", exc_info=True)

        if RCLONEMN:
            try:
                if str(DUPECLEAN).lower() == 'true':
                    duplicate_cleanup.setup()
                rclone.setup()
            except Exception as e:
                logger.error(f"Error in rclone/cleanup setup: {e}", exc_info=True)

    if str(PLEXDEBRID).lower() == 'true':
        from utils import boot_layout
        boot_layout.mark_started('plex_debrid')
        try:
            p.setup.pd_setup()
            pd_updater = p.update.PlexDebridUpdate()
            if str(PDUPDATE).lower() == 'true' and PDREPO:
                pd_updater.auto_update('plex_debrid', True)
            elif PDREPO:
                p.download.get_latest_release()
                pd_updater.auto_update('plex_debrid', False)
            else:
                pd_updater.auto_update('plex_debrid', False)
            boot_layout.mark_pd_ready()   # set up and started (for healthcheck.py)
        except Exception as e:
            boot_layout.mark_started('plex_debrid', False)   # not running
            boot_layout.clear_pd_ready()                     # healthcheck mustn't expect it
            logger.error(f"Error in plex_debrid setup: {e}", exc_info=True)

    blackhole.setup()

    try:
        ffprobe_monitor.setup()
    except Exception as e:
        logger.error(f"Error in ffprobe monitor setup: {e}", exc_info=True)

    start_process_monitor(logger)

    # Watch settings.json for changes from the plex_debrid interactive menu
    # or manual edits, and sync them back to .env
    try:
        from utils import settings_watcher
        settings_watcher.start()
    except Exception as e:
        logger.error(f"Error starting settings watcher: {e}", exc_info=True)

    # Start the centralized task scheduler (tasks registered during setup above)
    try:
        from utils import scheduled_tasks
        scheduled_tasks.register_all()
        scheduler.start()
    except Exception as e:
        logger.error(f"Error starting task scheduler: {e}", exc_info=True)

    # Startup finished: queued reloads may restart services now.
    from utils import boot_layout
    boot_layout.STARTUP_COMPLETE.set()

    while True:
        signal.pause()

if __name__ == "__main__":
    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGHUP, handle_sighup)
    # SIGCHLD must stay at SIG_DFL. SIG_IGN makes the kernel auto-reap
    # children, and CPython's subprocess then maps waitpid ECHILD to
    # returncode 0 for EVERY child — check=True never raises, the umount
    # fallback never runs, and crashes log as clean exits. Orphaned
    # grandchildren reparented to PID 1 are drained by
    # processes._reap_orphans() in the monitor loop instead.
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)

    main()
