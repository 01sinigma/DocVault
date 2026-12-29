"""Backward-compatible setup entrypoint delegating to src.setup_cli."""

from __future__ import annotations

from src.setup_cli import (  # noqa: F401
    ROOT_DIR,
    _build_mcp_server_entry,
    _ocria_models_present,
    _ocria_runtime_present,
    _print,
    _pull_embedder,
    _pull_ocria_nano,
    _pull_reranker,
    _venv_python,
    apply_safe_github_update,
    check_github_updates,
    client_mcp_paths,
    generate_mcp_configs,
    get_workspace_mcp_status,
    is_mcp_registered_in_file,
    main,
    prepare_portable_bundle,
    register_mcp_in_file,
    run_doctor,
    sync_installation,
    unregister_all_global_mcp,
    unregister_mcp_in_file,
    verify_installation,
    workspace_mcp_paths,
)

if __name__ == "__main__":
    main()
