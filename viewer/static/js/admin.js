function getCsrfToken() {
    var input = document.querySelector('input[name="csrfmiddlewaretoken"]');
    if (input && input.value) {
        return input.value;
    }
    var match = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
    return match ? decodeURIComponent(match[1]) : "";
}

function sendJSONAPICommand(url, operation, args) {

    var xmlhttp = new XMLHttpRequest();
    var body ={ operation : operation, args : args };
    var params = JSON.stringify( body );

    xmlhttp.onreadystatechange = function () {
        if (xmlhttp.readyState !== 4) {
            return;
        }
        var jsonResponse;
        try {
            jsonResponse = JSON.parse(xmlhttp.responseText);
        } catch (e) {
            spawnNotification("Could not parse server response", "error");
            return;
        }
        if (jsonResponse.error) {
            // API error envelope: {"error": {"code": "...", "message": "..."}}
            var errorMessage = typeof jsonResponse.error === "object" ? jsonResponse.error.message : jsonResponse.error;
            spawnNotification(errorMessage, "error");
        }
        else if (jsonResponse.hasOwnProperty('message')) {
            spawnNotification(jsonResponse.message, "success");
        }
        else {
            spawnNotification("Could not parse server response", "error");
        }
    };
    xmlhttp.open("POST", url, true);

    const token = localStorage.getItem("activeUserToken");
    const csrfToken = getCsrfToken();

    xmlhttp.setRequestHeader("Content-type", "application/json");
    if (token) {
        xmlhttp.setRequestHeader("Authorization", "Bearer " + token);
    }
    if (csrfToken) {
        xmlhttp.setRequestHeader("X-CSRFToken", csrfToken);
    }

    xmlhttp.send(params);

}

// In-page toast (js/pg-notify.js) instead of a desktop notification.
function spawnNotification(message, type) {
    window.PG.toast(message, { type: type || "info" });
}
