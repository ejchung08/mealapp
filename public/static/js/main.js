// Client-side helpers for the MealBridge auth pages.
// All of this is convenience only — app.py re-validates everything server-side.

document.addEventListener('DOMContentLoaded', () => {
    setupRoleFields();
    setupPasswordToggles();
    setupStrengthMeter();
    setupValidation();
    setupImagePreview();
    setupCurrentLocation();
    setupListingAssistant();
    setupScanner();
    setupPassPolling();
    setupShare();
    setupFragments();
    setupDeadline();
    setupChoiceExtras();
    setupAutosubmit();
    setupScanModal();
    setupTrackMap();
    autoDismissFlashes();
});

// A listing's deadline follows the end of its pickup window, which is the
// server's default too. Each half follows while it is empty or still the
// value it last copied, so a deadline the provider typed (or the assistant
// read from their note, like "request by 4pm") stays put.
function setupDeadline() {
    const box = document.querySelector('[data-deadline]');
    const form = box && box.closest('form');
    if (!form) return;
    const day = form.querySelector('#expires_on');
    const time = form.querySelector('#closes_at');
    const pickupDay = form.querySelector('#pickup_date');
    const pickupEnd = form.querySelector('#pickup_until');
    let last = { day: pickupDay.value, time: pickupEnd.value };

    const follow = () => {
        if (!day.value || day.value === last.day) day.value = pickupDay.value;
        if (!time.value || time.value === last.time) time.value = pickupEnd.value;
        last = { day: pickupDay.value, time: pickupEnd.value };
    };
    [pickupDay, pickupEnd].forEach((field) => field.addEventListener('input', follow));
    follow();
}

// Extras on tick-box groups: a text box that appears with "Other", and a
// "No restriction" box that clears the rest (and is cleared by any of them).
function setupChoiceExtras() {
    document.querySelectorAll('[data-other-for]').forEach((text) => {
        const other = text.form?.querySelector(`input[name="${text.dataset.otherFor}"][value="other"]`);
        if (!other) return;
        other.addEventListener('change', () => {
            text.hidden = !other.checked;
            if (other.checked) text.focus();
        });
    });
    document.querySelectorAll('[data-none-for]').forEach((none) => {
        const boxes = [...none.form.querySelectorAll(`input[name="${none.dataset.noneFor}"]`)];
        none.addEventListener('change', () => {
            if (none.checked) boxes.forEach((box) => { box.checked = false; });
        });
        boxes.forEach((box) => box.addEventListener('change', () => {
            if (box.checked) none.checked = false;
        }));
    });
    // On a listing, vegan food is vegetarian too.
    document.querySelectorAll('[data-listing-form] input[name="diets"][value="vegan"]').forEach((vegan) => {
        const vegetarian = vegan.form.querySelector('input[name="diets"][value="vegetarian"]');
        vegan.addEventListener('change', () => {
            if (vegan.checked && vegetarian) vegetarian.checked = true;
        });
    });
}

// Any "Scan" button opens the scanner over the current page instead of
// leaving it. The camera is switched off whenever the modal closes.
function setupScanModal() {
    const modal = document.querySelector('[data-scan-modal]');
    if (!modal || typeof modal.showModal !== 'function') return;
    const scanner = modal.querySelector('[data-scanner]');

    document.querySelectorAll('[data-scan-open]').forEach((button) => {
        button.addEventListener('click', (event) => {
            event.preventDefault();
            modal.showModal();
            modal.querySelector('[data-scanner-start]')?.focus();
        });
    });
    modal.querySelector('[data-scan-close]')?.addEventListener('click', () => modal.close());
    // A click on the dimmed backdrop lands on the dialog itself.
    modal.addEventListener('click', (event) => {
        if (event.target === modal) modal.close();
    });
    modal.addEventListener('close', () => scanner?.stopScanner?.());
}

// The pickup screen's map: the pickup point and the organization as two
// labelled dots with a dashed line between them, on a greyed-out map.
function setupTrackMap() {
    const box = document.querySelector('[data-track-map]');
    if (!box || !window.L) return;
    let places;
    try {
        places = JSON.parse(box.dataset.trackMap);
    } catch {
        return;
    }
    const map = window.L.map(box, { scrollWheelZoom: false, zoomControl: true, attributionControl: true });
    // OpenStreetMap's own tiles need no key; the stylesheet greys them out so
    // only the two places stand out.
    window.L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', {
        maxZoom: 19,
        attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors',
    }).addTo(map);

    const css = getComputedStyle(document.documentElement);
    const colors = {
        pickup: css.getPropertyValue('--brand').trim() || '#15884a',
        org: css.getPropertyValue('--text').trim() || '#191f28',
    };
    const points = [];
    for (const key of ['pickup', 'org']) {
        const place = places[key];
        if (!place) continue;
        const at = [place.lat, place.lng];
        points.push(at);
        window.L.circleMarker(at, {
            radius: 9, color: '#fff', weight: 3, fillColor: colors[key], fillOpacity: 1,
        }).addTo(map).bindTooltip(place.label, {
            permanent: true, direction: 'top', offset: [0, -12], className: `map-label map-label-${key}`,
        });
    }
    if (points.length === 2) {
        window.L.polyline(points, { color: colors.org, weight: 2, opacity: 0.55, dashArray: '6 8' }).addTo(map);
        map.fitBounds(points, { padding: [70, 70], maxZoom: 16 });
    } else if (points.length === 1) {
        map.setView(points[0], 15);
    }
}

// Selects that apply as soon as they change, like the sort order on Needs.
function setupAutosubmit() {
    document.querySelectorAll('select[data-autosubmit]').forEach((select) => {
        select.addEventListener('change', () => select.form.requestSubmit());
    });
}

// Ask the browser where the viewer is, so "near you" follows them around
// instead of using the address they typed when they signed up. The position is
// only sent to this app, and only when the button is pressed.
function setupCurrentLocation() {
    const button = document.querySelector('[data-use-location]');
    if (!button) return;

    const bar = button.closest('[data-location-bar]');
    const fail = (message) => {
        button.disabled = false;
        button.textContent = 'Use my current location';
        if (bar) bar.append(' ' + message);
    };

    button.addEventListener('click', () => {
        if (!navigator.geolocation) {
            fail('This browser cannot share a location.');
            return;
        }
        button.disabled = true;
        button.textContent = 'Locating…';

        navigator.geolocation.getCurrentPosition(
            async (position) => {
                try {
                    const response = await fetch('/location', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({
                            lat: position.coords.latitude,
                            lng: position.coords.longitude,
                        }),
                    });
                    // A logged-out POST redirects to the login page, which is
                    // still a 200 — so check for the JSON answer, not the code.
                    const result = await response.json().catch(() => null);
                    if (!response.ok || !result || !result.ok) throw new Error('rejected');
                    window.location.reload();
                } catch {
                    fail('Could not save that location.');
                }
            },
            () => fail('Location permission was declined.'),
            { timeout: 10000, maximumAge: 60000 }
        );
    });
}

// Show the chosen photo before the listing is posted, shrinking it first if
// it is too big to send: the server takes at most 4 MB, and phone cameras
// often produce more than that.
const PHOTO_LIMIT = 3.5 * 1024 * 1024;

function setupImagePreview() {
    const input = document.getElementById('image');
    const preview = document.querySelector('[data-preview]');
    if (!input || !preview) return;

    input.addEventListener('change', async () => {
        let file = input.files[0];
        if (preview.src.startsWith('blob:')) URL.revokeObjectURL(preview.src);
        if (!file) {
            // Back to the photo kept from an earlier try, if there is one.
            if (preview.dataset.keptSrc) preview.src = preview.dataset.keptSrc;
            preview.hidden = !preview.dataset.keptSrc;
            return;
        }
        if (file.size > PHOTO_LIMIT) {
            const smaller = await shrinkPhoto(file).catch(() => null);
            if (smaller) {
                const swap = new DataTransfer();
                swap.items.add(smaller);
                input.files = swap.files;
                file = smaller;
            }
        }
        preview.src = URL.createObjectURL(file);
        preview.hidden = false;
    });
}

// A JPEG copy of a photo no larger than 2000px on its longest side.
async function shrinkPhoto(file) {
    const bitmap = await createImageBitmap(file);
    const scale = Math.min(1, 2000 / Math.max(bitmap.width, bitmap.height));
    const canvas = document.createElement('canvas');
    canvas.width = Math.round(bitmap.width * scale);
    canvas.height = Math.round(bitmap.height * scale);
    canvas.getContext('2d').drawImage(bitmap, 0, 0, canvas.width, canvas.height);
    bitmap.close();
    const blob = await new Promise((resolve) => canvas.toBlob(resolve, 'image/jpeg', 0.85));
    if (!blob) return null;
    const name = file.name.replace(/\.[^.]+$/, '') + '.jpg';
    return new File([blob], name, { type: 'image/jpeg' });
}

// Show only the fields that belong to the selected role. Hidden inputs are
// disabled so they are neither submitted nor validated.
function setupRoleFields() {
    const sections = document.querySelectorAll('.role-fields');
    const radios = document.querySelectorAll('input[name="role"]');
    if (!sections.length || !radios.length) return;

    function apply() {
        const selected = document.querySelector('input[name="role"]:checked');
        sections.forEach((section) => {
            const active = selected && section.dataset.role === selected.value;
            section.hidden = !active;
            section.querySelectorAll('input, select, textarea').forEach((input) => {
                input.disabled = !active;
                if (!active) clearError(input);
            });
        });
    }

    radios.forEach((radio) => radio.addEventListener('change', apply));
    apply();
}

function setupPasswordToggles() {
    document.querySelectorAll('.toggle-password').forEach((button) => {
        button.addEventListener('click', () => {
            const input = document.getElementById(button.dataset.target);
            if (!input) return;
            const showing = input.type === 'text';
            input.type = showing ? 'password' : 'text';
            button.textContent = showing ? 'Show' : 'Hide';
            button.setAttribute('aria-label', showing ? 'Show password' : 'Hide password');
        });
    });
}

function scorePassword(value) {
    let score = 0;
    if (value.length >= 8) score++;
    if (value.length >= 12) score++;
    if (/[A-Z]/.test(value) && /[a-z]/.test(value)) score++;
    if (/\d/.test(value)) score++;
    if (/[^A-Za-z0-9]/.test(value)) score++;
    return Math.min(score, 4);
}

function setupStrengthMeter() {
    const meter = document.querySelector('[data-strength]');
    const input = document.getElementById('password');
    if (!meter || !input) return;

    const bar = meter.querySelector('.strength-bar span');
    const label = meter.querySelector('.strength-label');
    const levels = [
        { text: 'Too short', color: '#d4635a', width: '15%' },
        { text: 'Weak', color: '#d4635a', width: '30%' },
        { text: 'Fair', color: '#e8a33d', width: '55%' },
        { text: 'Good', color: '#7fb069', width: '80%' },
        { text: 'Strong', color: '#2f8f5b', width: '100%' },
    ];

    input.addEventListener('input', () => {
        if (!input.value) {
            meter.hidden = true;
            return;
        }
        meter.hidden = false;
        const level = levels[scorePassword(input.value)];
        bar.style.width = level.width;
        bar.style.background = level.color;
        label.textContent = level.text;
    });
}

// Where a field's error message goes: after the field, or after the whole
// row for a password with its Show button or a tick box inside its label.
function errorAnchor(input) {
    if (input.type === 'checkbox') return input.closest('label') || input;
    return input.closest('.password-field') || input;
}

function showError(input, message) {
    clearError(input);
    input.classList.add('invalid');
    const note = document.createElement('p');
    note.className = 'field-error';
    note.textContent = message;
    errorAnchor(input).after(note);
}

function clearError(input) {
    input.classList.remove('invalid');
    const sibling = errorAnchor(input).nextElementSibling;
    if (sibling && sibling.classList.contains('field-error')) sibling.remove();
}

function setupValidation() {
    document.querySelectorAll('form[data-validate]').forEach((form) => {
        form.addEventListener('submit', (event) => {
            let valid = true;

            const rolePicker = form.querySelector('.role-picker');
            if (rolePicker) {
                rolePicker.querySelector('.field-error')?.remove();
                if (!form.querySelector('input[name="role"]:checked')) {
                    const note = document.createElement('p');
                    note.className = 'field-error';
                    note.textContent = 'Please choose whether you provide or receive food.';
                    rolePicker.append(note);
                    valid = false;
                }
            }

            form.querySelectorAll('input[required]:not(:disabled), select[required]:not(:disabled)').forEach((input) => {
                clearError(input);
                const empty = input.type === 'checkbox' ? !input.checked : !input.value.trim();
                if (empty) {
                    showError(input, input.type === 'checkbox' ? 'Please tick this to continue.' : 'This field is required.');
                    valid = false;
                }
            });

            const email = form.querySelector('input[type="email"]');
            if (email && email.value.trim() && !/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(email.value.trim())) {
                showError(email, 'Please enter a valid email address.');
                valid = false;
            }

            // A listing's times, checked here so a mistake never costs a round
            // trip. "HH:MM" strings compare correctly as text.
            const opens = form.querySelector('#pickup_time');
            const closes = form.querySelector('#pickup_until');
            if (opens && closes && opens.value && closes.value && closes.value <= opens.value) {
                showError(closes, 'The pickup window must close after it opens.');
                valid = false;
            }
            const pickupDay = form.querySelector('#pickup_date');
            const lastDay = form.querySelector('#expires_on');
            const lastTime = form.querySelector('#closes_at');
            if (pickupDay && lastDay && pickupDay.value && lastDay.value) {
                if (lastDay.value > pickupDay.value) {
                    showError(lastDay, 'Requests have to close by the pickup day.');
                    valid = false;
                } else if (lastDay.value === pickupDay.value && closes && closes.value && lastTime.value
                        && lastTime.value > closes.value) {
                    showError(lastTime, 'Requests have to close by the end of the pickup window.');
                    valid = false;
                }
            }

            const password = form.querySelector('#password');
            const confirm = form.querySelector('#confirm_password');
            if (confirm && password) {
                if (password.value.length < 8) {
                    showError(password, 'Password must be at least 8 characters.');
                    valid = false;
                } else if (password.value !== confirm.value) {
                    showError(confirm, 'Passwords do not match.');
                    valid = false;
                }
            }

            if (!valid) {
                event.preventDefault();
                form.querySelector('.invalid')?.focus();
            }
        });

        form.querySelectorAll('input, select').forEach((input) => {
            input.addEventListener('input', () => clearError(input));
        });

        // Problems the server found, marked on just the fields to fix.
        const found = form.querySelector('[data-field-errors]');
        if (found) {
            Object.entries(JSON.parse(found.textContent)).forEach(([name, message]) => {
                const field = form.elements.namedItem(name);
                if (field && field.nodeType === 1) showError(field, message);
            });
            form.querySelector('.invalid')?.focus();
        }
    });
}

function autoDismissFlashes() {
    document.querySelectorAll('.flash-success').forEach((flash) => {
        setTimeout(() => {
            flash.style.transition = 'opacity .4s';
            flash.style.opacity = '0';
            setTimeout(() => flash.remove(), 400);
        }, 4000);
    });
}

// ---------------------------------------------------------------- listings

// Fill the listing form from the provider's own words. The server drafts the
// fields (with GPT when a key is set, simple rules otherwise); every one
// it fills is highlighted, and publishing then needs a tick to say they were
// checked.
function setupListingAssistant() {
    const box = document.querySelector('[data-assistant]');
    const form = document.querySelector('[data-listing-form]');
    if (!box || !form) return;

    const text = box.querySelector('[data-assist-text]');
    const run = box.querySelector('[data-assist-run]');
    const status = box.querySelector('[data-assist-status]');
    const result = box.querySelector('[data-assist-result]');

    run.addEventListener('click', async () => {
        const note = text.value.trim();
        if (note.length < 8) {
            status.textContent = 'Write a sentence or two about the food first.';
            text.focus();
            return;
        }
        run.disabled = true;
        status.textContent = 'Reading your note…';
        try {
            const response = await fetch(box.dataset.endpoint, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ text: note }),
            });
            const draft = await response.json().catch(() => null);
            if (!response.ok || !draft || !draft.fields) {
                throw new Error((draft && draft.error) || '');
            }
            const filled = applyDraft(form, draft.fields);
            showAssistList(box, 'missing', draft.missing);
            showAssistList(box, 'assumptions', draft.assumptions);
            result.hidden = false;
            if (filled) {
                markAssisted(form, draft.source);
                status.textContent = `Filled in ${filled} field${filled === 1 ? '' : 's'}`
                    + `${draft.source === 'ai' ? ' with AI' : ''} — check the highlighted ones below.`;
            } else {
                status.textContent = 'Nothing could be read from that. Try adding the amount, the pickup time and how it is stored.';
            }
        } catch (error) {
            status.textContent = error.message
                || 'The assistant is unavailable right now — please fill in the form directly.';
        } finally {
            run.disabled = false;
        }
    });
}

// Put drafted values into the form. Tick boxes are only ever ticked, never
// cleared, so an allergen the provider already marked is not lost.
function applyDraft(form, fields) {
    let filled = 0;
    Object.entries(fields).forEach(([name, value]) => {
        if (Array.isArray(value)) {
            value.forEach((key) => {
                const box = form.querySelector(`input[type="checkbox"][name="${name}"][value="${key}"]`);
                if (box && !box.checked) {
                    box.checked = true;
                    box.closest('.check-item')?.classList.add('ai-filled');
                    filled += 1;
                }
            });
            return;
        }
        if (!value) return;
        const field = form.elements.namedItem(name);
        if (!field || field.type === 'file' || field.type === 'hidden') return;
        field.value = value;
        if (field.value !== String(value)) return;  // e.g. a select without that option
        // As if typed, so the deadline can follow a drafted pickup window.
        field.dispatchEvent(new Event('input', { bubbles: true }));
        field.classList.add('ai-filled');
        field.addEventListener('input', () => field.classList.remove('ai-filled'), { once: true });
        clearError(field);
        filled += 1;
    });
    return filled;
}

function showAssistList(box, kind, items) {
    const list = box.querySelector(`[data-assist-${kind}]`);
    const wrap = box.querySelector(`[data-assist-${kind}-wrap]`);
    list.replaceChildren(...(items || []).map((item) => {
        const entry = document.createElement('li');
        entry.textContent = item;
        return entry;
    }));
    wrap.hidden = !(items && items.length);
}

function markAssisted(form, source) {
    form.querySelector('[data-ai-flag]').value = source === 'ai' ? 'ai' : 'rules';
    const review = form.querySelector('[data-review]');
    if (!review) return;
    review.hidden = false;
    const tick = review.querySelector('input');
    tick.disabled = false;
    tick.required = true;
}

// ---------------------------------------------------------------- pickups

// The provider's camera scanner. Browsers with a built-in barcode reader use
// it; the others load jsQR (pinned by hash) the first time the camera starts.
// The scanner can be on the scan page and in the scan modal; each one runs
// on its own, and leaves its stop() on the element so the modal can turn the
// camera off when it closes.
function setupScanner() {
    document.querySelectorAll('[data-scanner]').forEach(setupOneScanner);
}

function setupOneScanner(root) {
    const video = root.querySelector('[data-scanner-video]');
    const idle = root.querySelector('[data-scanner-idle]');
    const start = root.querySelector('[data-scanner-start]');
    const status = root.querySelector('[data-scanner-status]');
    const say = (message) => { status.textContent = message; };
    let stream = null;
    let detect = null;
    let running = false;
    let busy = false;

    // Cameras are only offered to pages on https or localhost.
    if (!window.isSecureContext || !navigator.mediaDevices?.getUserMedia) {
        start.disabled = true;
        say("The camera needs a secure (https) connection. Scan with your phone's camera app instead, or type the code.");
        return;
    }

    function stop() {
        running = false;
        stream?.getTracks().forEach((track) => track.stop());
        stream = null;
        video.hidden = true;
        idle.hidden = false;
        start.textContent = 'Start camera';
    }
    root.stopScanner = stop;

    async function tick() {
        if (!running) return;
        if (!busy && video.readyState >= 2) {
            busy = true;
            try {
                const text = await detect(video);
                const token = text && pickupToken(text);
                if (token) {
                    say('Pass found — opening…');
                    stop();
                    window.location.href = root.dataset.pickupBase.replace('TOKEN', token) + '?via=qr';
                    return;
                }
                if (text) say('That QR code is not a MealBridge pickup pass.');
            } catch {
                // One unreadable frame is normal; keep looking.
            }
            busy = false;
        }
        // Six or so checks a second is plenty, and spares the battery.
        setTimeout(() => requestAnimationFrame(tick), 160);
    }

    start.addEventListener('click', async () => {
        if (running) {
            stop();
            say('');
            return;
        }
        start.disabled = true;
        say('Starting camera…');
        try {
            detect = detect || await makeDetector(root);
            stream = await navigator.mediaDevices.getUserMedia({
                video: { facingMode: 'environment' },
                audio: false,
            });
        } catch (error) {
            start.disabled = false;
            say(error && error.name === 'NotAllowedError'
                ? 'Camera permission was declined. Type the code instead.'
                : (error && error.message) || 'Could not start the camera. Type the code instead.');
            return;
        }
        video.srcObject = stream;
        video.hidden = false;
        idle.hidden = true;
        await video.play().catch(() => {});
        running = true;
        start.disabled = false;
        start.textContent = 'Stop camera';
        say('Looking for a pickup pass…');
        requestAnimationFrame(tick);
    });
}

// Only the token is read from a scanned code. The address in front of it is
// ignored on purpose: a pass may have been printed with another host (a
// laptop's 127.0.0.1), and a QR code can then never send the provider
// somewhere else — at most it names a pass, which the server checks.
function pickupToken(text) {
    const match = /\/pickup\/([0-9a-f]{32})(?:[/?#]|$)/i.exec(text);
    return match ? match[1] : null;
}

async function makeDetector(root) {
    if ('BarcodeDetector' in window) {
        try {
            const formats = await window.BarcodeDetector.getSupportedFormats();
            if (formats.includes('qr_code')) {
                const detector = new window.BarcodeDetector({ formats: ['qr_code'] });
                return async (video) => {
                    const codes = await detector.detect(video);
                    return codes.length ? codes[0].rawValue : null;
                };
            }
        } catch {
            // Fall through to jsQR.
        }
    }
    await loadScript(root.dataset.jsqrSrc, root.dataset.jsqrIntegrity);
    const canvas = document.createElement('canvas');
    const context = canvas.getContext('2d', { willReadFrequently: true });
    return async (video) => {
        const { videoWidth: width, videoHeight: height } = video;
        if (!width || !height) return null;
        // Decoding a full-resolution frame every tick is wasted work.
        const scale = Math.min(1, 640 / Math.max(width, height));
        canvas.width = Math.round(width * scale);
        canvas.height = Math.round(height * scale);
        context.drawImage(video, 0, 0, canvas.width, canvas.height);
        const frame = context.getImageData(0, 0, canvas.width, canvas.height);
        const code = window.jsQR(frame.data, frame.width, frame.height, { inversionAttempts: 'dontInvert' });
        return code ? code.data : null;
    };
}

function loadScript(src, integrity) {
    return new Promise((resolve, reject) => {
        if (window.jsQR) {
            resolve();
            return;
        }
        const script = document.createElement('script');
        script.src = src;
        script.integrity = integrity;
        script.crossOrigin = 'anonymous';
        script.onload = () => resolve();
        script.onerror = () => reject(new Error('Could not load the QR reader. Type the code instead.'));
        document.head.append(script);
    });
}

// An open pickup pass checks in every few seconds, so the person holding it
// sees it turn to "handed over" the moment the provider confirms, and the
// provider's pending handover turns to complete once receipt is confirmed.
function setupPassPolling() {
    const passes = [...document.querySelectorAll('[data-pass-status-url]')]
        .filter((pass) => ['accepted', 'collected'].includes(pass.dataset.passStatus));
    if (!passes.length) return;

    const check = async () => {
        if (document.visibilityState !== 'visible') return;
        for (const pass of passes) {
            try {
                const response = await fetch(pass.dataset.passStatusUrl, { cache: 'no-store' });
                const data = await response.json();
                if (data.status && data.status !== pass.dataset.passStatus) {
                    window.location.reload();
                    return;
                }
            } catch {
                // Offline for a moment; the next check will catch up.
            }
        }
    };
    setInterval(check, 5000);
    // A phone that was locked while the food was handed over catches up the
    // moment it is looked at again.
    document.addEventListener('visibilitychange', check);
}

// Hand a pass link to whoever collects: the phone's share sheet where there
// is one, the clipboard otherwise.
function setupShare() {
    document.querySelectorAll('[data-share-url]').forEach((button) => {
        const label = button.textContent;
        button.addEventListener('click', async () => {
            const url = button.dataset.shareUrl;
            if (navigator.share) {
                try {
                    await navigator.share({ title: button.dataset.shareTitle || 'Pickup pass', url });
                    return;
                } catch (error) {
                    if (error.name === 'AbortError') return;
                }
            }
            try {
                await navigator.clipboard.writeText(url);
                button.textContent = 'Link copied';
            } catch {
                window.prompt('Copy this link and send it to whoever is collecting:', url);
            }
            setTimeout(() => { button.textContent = label; }, 2500);
        });
    });
}

// Sections the server finishes after the page has loaded — the AI match
// review and the impact summary — so the page itself never waits on the AI.
function setupFragments() {
    document.querySelectorAll('[data-fragment-url]').forEach(async (element) => {
        try {
            const response = await fetch(element.dataset.fragmentUrl, { cache: 'no-store' });
            if (!response.ok) throw new Error(String(response.status));
            const html = await response.text();
            if (html.trim()) {
                element.outerHTML = html;
                return;
            }
        } catch {
            // Keep what is already on the page.
        }
        element.querySelector('[data-ai-loading]')?.remove();
    });
}
