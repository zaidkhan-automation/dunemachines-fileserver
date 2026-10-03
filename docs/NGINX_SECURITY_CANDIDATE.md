# Fileserver Nginx security candidate

This worktree does not modify the live Nginx configuration. The fileserver
application has no `StaticFiles` mount and does not serve a filesystem root;
assets are authorized by the API and returned through MinIO signed URLs or the
streaming asset endpoint. A broad `/home/duniverse` alias is therefore not an
application requirement.

The deployment change should remove any broad alias such as:

```nginx
location / {
    alias /home/duniverse/;
}
```

and retain only the existing API proxy locations. If a legacy static location
must remain during client migration, it should be explicitly denied until a
reviewed, exact artifact directory is identified:

```nginx
location ^~ /userfiles/ {
    return 404;
}
```

Do not replace this with an alias to the whole home directory. No application
code in this candidate depends on a public filesystem path.

The desktop/browser WebSocket clients still use query-string token
authentication, so preserve that request compatibility while ensuring access
logs never record the query string. The exact existing `log_format` must be
retained field-for-field by the operator; replace only the request target with
`$uri` (which excludes arguments), for example:

```nginx
log_format fileserver_safe '$remote_addr - $remote_user [$time_local] '
    '"$request_method $uri $server_protocol" $status $body_bytes_sent '
    '"$http_referer" "$http_user_agent"';
access_log /var/log/nginx/fileserver_access.log fileserver_safe;
```

Validate with `nginx -t` and a redacted-log test before any reload. No reload
or production change is part of this candidate.
