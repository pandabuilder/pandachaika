// Interactive API docs (/api/v1/docs/): Swagger UI on the generated OpenAPI document.
(function () {
  "use strict";
  const container = document.getElementById("swagger-ui");
  if (!container || typeof SwaggerUIBundle === "undefined") {
    return;
  }

  function getCsrfToken() {
    const input = document.querySelector('input[name="csrfmiddlewaretoken"]');
    if (input && input.value) {
      return input.value;
    }
    const match = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
    return match ? decodeURIComponent(match[1]) : "";
  }

  const SAFE_METHODS = new Set(["GET", "HEAD", "OPTIONS", "TRACE"]);

  SwaggerUIBundle({
    url: container.dataset.openapiUrl,
    domNode: container,
    deepLinking: true,
    docExpansion: "none",
    filter: true,
    persistAuthorization: true,
    tryItOutEnabled: false,
    // Session-authenticated try-it-out requests send the session cookie and CSRF header.
    withCredentials: true,
    requestInterceptor: function (req) {
      const method = (req.method || "GET").toUpperCase();
      if (!SAFE_METHODS.has(method)) {
        req.headers = req.headers || {};
        const hasAuth = Object.keys(req.headers).some(function (k) {
          return k.toLowerCase() === "authorization" && req.headers[k];
        });
        if (!hasAuth) {
          const csrfToken = getCsrfToken();
          if (csrfToken) {
            req.headers["X-CSRFToken"] = csrfToken;
          }
        }
      }
      return req;
    },
  });
})();
