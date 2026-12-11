// Staff tools on the archive and gallery pages: JSON API commands (e.g. "Match" in include/archive_edit.html).

function getCsrfToken() {
    const input = document.querySelector('input[name="csrfmiddlewaretoken"]');
    if (input && input.value) {
        return input.value;
    }
    const match = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
    return match ? decodeURIComponent(match[1]) : "";
}

function sendJSONAPICommand(url, operation, args) {
    const headers = { "Content-Type": "application/json" };
    let token = null;
    try {
        token = localStorage.getItem("activeUserToken");
    } catch (e) {
        // Storage is blocked: the session cookie still authenticates the request.
    }
    if (token) {
        headers["Authorization"] = "Bearer " + token;
    }
    const csrfToken = getCsrfToken();
    if (csrfToken) {
        headers["X-CSRFToken"] = csrfToken;
    }

    return fetch(url, {
        method: "POST",
        headers: headers,
        credentials: "same-origin",
        body: JSON.stringify({ operation: operation, args: args }),
    })
        .then(function (response) {
            return response.json().catch(function () {
                throw new Error("Could not parse server response (HTTP " + response.status + ")");
            });
        })
        .then(function (jsonResponse) {
            if (jsonResponse.error) {
                // API error envelope: {"error": {"code": "...", "message": "..."}}
                const errorMessage = typeof jsonResponse.error === "object" ? jsonResponse.error.message : jsonResponse.error;
                spawnNotification(errorMessage, "error");
            } else if (Object.prototype.hasOwnProperty.call(jsonResponse, "message")) {
                spawnNotification(jsonResponse.message, "success");
            } else {
                spawnNotification("Could not parse server response", "error");
            }
            return jsonResponse;
        })
        .catch(function (err) {
            spawnNotification(err.message || "Request failed", "error");
        });
}

// In-page toast (js/pg-notify.js) instead of a desktop notification.
function spawnNotification(message, type) {
    window.PG.toast(message, { type: type || "info" });
}
