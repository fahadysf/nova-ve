{
    auto_https off
    admin off
}

:80 {
    encode zstd gzip
    root * __FRONTEND_ROOT__

    route {
        handle /mcp {
            reverse_proxy 127.0.0.1:8000 {
                flush_interval -1
            }
        }

        @api path /api/*
        handle @api {
            reverse_proxy 127.0.0.1:8000
        }

        # Root-level version routes (#457). Exact paths, matched case-insensitively
        # like every path here; any other root path still falls through to the
        # single-page app below.
        @version path /VERSION /local_version /online_version
        handle @version {
            reverse_proxy 127.0.0.1:8000
        }

        @ws path /ws/*
        handle @ws {
            reverse_proxy 127.0.0.1:8000
        }

        @html5 path /html5*
        handle @html5 {
            reverse_proxy 127.0.0.1:8081
        }

        try_files {path} {path}/ /index.html
        file_server
    }
}
