# How does a service directory identify Dewey?

Register the deployment's HTTPS origin, service owner and installed version.
Use `dewey --json version` for the source version. Keep the [runtime settings](configuration.md)
and credentials in the selected deployment.

| Question | Read operation |
| --- | --- |
| Is the process responding? | `GET /healthz` and `GET /health` |
| Is the installation ready to serve? | `GET /readyz` |
| What does the installation advertise? | `GET /obs_services` and `GET /obs_documentation` |
| Which subsystem needs attention? | `GET /api_health`, `GET /endpoint_health`, `GET /db_health`, `GET /auth_health` and `GET /my_health` |

Use the response appropriate to the caller's access. Registration, sharing and
delivery each have their own [service contracts](apis.md). Health responses cannot
establish that a recipient retrieved the file.
