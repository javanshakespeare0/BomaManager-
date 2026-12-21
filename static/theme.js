(function () {
    var storedTheme = localStorage.getItem('boma-theme');
    var activeTheme = storedTheme === 'dark' ? 'dark' : 'light';
    document.documentElement.dataset.theme = activeTheme;

    document.addEventListener('DOMContentLoaded', function () {
        var selectors = document.querySelectorAll('[data-theme-selector]');
        if (!selectors.length) {
            var control = document.createElement('label');
            control.className = 'theme-control theme-control-floating';
            control.innerHTML = '<span>Theme</span><select data-theme-selector aria-label="Choose light or dark theme"><option value="light">Light</option><option value="dark">Dark</option></select>';
            document.body.appendChild(control);
            selectors = document.querySelectorAll('[data-theme-selector]');
        }

        selectors.forEach(function (selector) {
            selector.value = activeTheme;
            selector.addEventListener('change', function () {
                activeTheme = selector.value === 'dark' ? 'dark' : 'light';
                document.documentElement.dataset.theme = activeTheme;
                localStorage.setItem('boma-theme', activeTheme);
                selectors.forEach(function (otherSelector) {
                    otherSelector.value = activeTheme;
                });
            });
        });
    });
})();
