"""Install diagnostics before importing the main bootstrap module."""


def main():
    import multiprocessing
    import sys

    # A frozen build re-enters this entry point for every multiprocessing
    # child (the native window process). Answer that handshake before any
    # argument parsing, or the child exits and the window never opens.
    multiprocessing.freeze_support()

    # Dispatch the lightweight frozen worker before diagnostics or bootstrap.
    from .native_startup_progress import WORKER_FLAG
    if sys.argv[1:2] == [WORKER_FLAG]:
        from .native_startup_progress import worker_main
        return worker_main(sys.argv[2:])

    # The frozen application is also the owned codec executable. Never enter
    # the GUI/bootstrap path for a malformed internal worker invocation.
    if '--internal-ugoira-codec' in sys.argv[1:]:
        if (not getattr(sys, 'frozen', False) or len(sys.argv) != 3
                or sys.argv[1] != '--internal-ugoira-codec'):
            return 1
        try:
            from .ugoira_mp4_worker import run as codec_run
            return codec_run(sys.argv[2])
        except Exception:
            # The codec log must not expose paths or image metadata.
            return 1
    try:
        from .crash_evidence import install
        install()
    except Exception:
        # Diagnostics must not prevent the application from starting.
        pass
    from .bootstrap import main as bootstrap_main
    return bootstrap_main()
