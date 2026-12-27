# Isolated Kingdee MCP. Never forward ERP browser cookies to the MCP transport.
location = /__kingdee_ha_ready { return 404; }
location = /mcp {
    client_max_body_size 1m;
    proxy_set_header Host erp.example.com;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header Cookie "";
    proxy_set_header Connection close;
    proxy_pass http://192.0.2.10:18299;
}
location ~ ^/(?:\.well-known/(?:oauth-protected-resource|oauth-authorization-server)/mcp|mcp/(?:resource-metadata|\.well-known/(?:oauth-protected-resource|openid-configuration|oauth-authorization-server)))$ {
    proxy_set_header Cookie "";
    proxy_set_header Authorization "";
    proxy_pass http://192.0.2.10:18299;
}
location ~ ^/mcp/(?:account|bind(?:/callback)?|oauth/(?:authorize|token|register|revoke))$ {
    access_log off;
    error_log /dev/null crit;
    client_max_body_size 32k;
    client_body_buffer_size 40k;
    proxy_set_header Host erp.example.com;
    proxy_set_header Connection close;
    proxy_set_header Authorization "";
    proxy_set_header X-Real-IP $remote_addr;
    set $kd_bind_cookie "";
    if ($http_cookie ~ "(?:^|; *)__Host-kd_login=([A-Za-z0-9_-]{43})(?:;|$)") {
        set $kd_bind_cookie "__Host-kd_login=$1";
    }
    proxy_set_header Cookie $kd_bind_cookie;
    proxy_pass http://192.0.2.10:18299;
}
