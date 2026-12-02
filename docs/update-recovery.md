# Update recovery and cancellation

The built-in updater verifies and prepares the release in a staging directory before stopping accounts. It does not modify the shared Python environment or replace WhatsApp authentication data.

## Before cutover

Download and dependency preparation remain cancellable. Threaded archive extraction must settle before the transaction can release its lock or dispose of its staging directory. A cancelled preparation never stops an account or switches the installed code.

## Once accounts start stopping

Quiescing, directory replacement, reload, health verification and any rollback run as one protected operation. A caller cancellation request is deferred until this operation has settled, including repeated cancellation requests. The transaction lock stays held throughout. A successfully completed update remains `completed`; cancellation does not overwrite its real outcome with a generic failure.

Recovery uses the account IDs captured before stopping and AstrBot's full `PlatformManager.reload` path. It checks the new run task and the Gateway HTTP health response. When an enabled account was connected before the update, the check also waits for WhatsApp login to reconnect. Accounts that were already offline or waiting for a QR code only need to pass the HTTP check. Recovery respects changes to enabled accounts and attempts to restore each one when another fails.

If the management page owned a running Gateway, the reloaded plugin reopens it and applies the same reconnection check. Rollback stops the replacement plugin's Gateway before restoring the old directory.

If new-version health fails, its running Gateways/tasks are stopped before restoring the backup. The restored version must pass runtime health too: successful plugin registration alone is insufficient. Failed recovery is reported as `recoveryError` or `rollbackError`; staging/remaining backup directories are retained for inspection, not silently discarded.

The update check verifies reconnection for previously connected accounts without sending a test message. Forced process termination, power loss, external processes modifying the same installation, and filesystem failures beyond the updater's rollback capabilities still require operator recovery. Keep separate code and authentication-data backups.

## Continuous evidence

The [shared validation workflow](../.github/workflows/validate-runtime.yml) runs the OS and Node.js matrix and tests native integration with the minimum and current AstrBot versions. Release candidates use the same exact-commit checkout and must pass all jobs before publication. These tests cover platform-task ownership, quiescence and restart, configuration persistence, Web JSON compatibility and stable group sessions. They use a simulated Gateway.

Framework dependencies come from each checked-out release's declared requirements, so they are not an immutable transitive lock. The job retains the plugin/framework commit IDs, resolved environment and integration log for seven days to make the tested environment explicit. Update the framework matrix when the supported release range changes.
