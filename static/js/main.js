// Client-side helpers for the MealBridge auth pages.
// All of this is convenience only — app.py re-validates everything server-side.

document.addEventListener('DOMContentLoaded', () => {
    setupRoleFields();
    setupPasswordToggles();
    setupStrengthMeter();
    setupValidation();
    setupImagePreview();
    setupCurrentLocation();
    autoDismissFlashes();
});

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

// Show the chosen photo before the meal is posted.
function setupImagePreview() {
    const input = document.getElementById('image');
    const preview = document.querySelector('[data-preview]');
    if (!input || !preview) return;

    input.addEventListener('change', () => {
        const file = input.files[0];
        if (preview.src) URL.revokeObjectURL(preview.src);
        if (!file) {
            preview.hidden = true;
            return;
        }
        preview.src = URL.createObjectURL(file);
        preview.hidden = false;
    });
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
            section.querySelectorAll('input').forEach((input) => {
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

function showError(input, message) {
    clearError(input);
    input.classList.add('invalid');
    const note = document.createElement('p');
    note.className = 'field-error';
    note.textContent = message;
    (input.closest('.password-field') || input).after(note);
}

function clearError(input) {
    input.classList.remove('invalid');
    const sibling = (input.closest('.password-field') || input).nextElementSibling;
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
                    note.textContent = 'Please choose donor or community member.';
                    rolePicker.append(note);
                    valid = false;
                }
            }

            form.querySelectorAll('input[required]:not(:disabled), select[required]:not(:disabled)').forEach((input) => {
                clearError(input);
                if (!input.value.trim()) {
                    showError(input, 'This field is required.');
                    valid = false;
                }
            });

            const email = form.querySelector('input[type="email"]');
            if (email && email.value.trim() && !/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(email.value.trim())) {
                showError(email, 'Please enter a valid email address.');
                valid = false;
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
