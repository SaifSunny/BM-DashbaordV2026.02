// main.js (FINAL)
// ✅ Removed ALL previous daterangepicker/moment code
// ✅ Uses your FINAL XR date picker (as provided)
// ✅ Keeps Restaurant dropdown code
// ✅ Supports multiple components on same page
// ✅ No dependency on moment / daterangepicker

(function() {
    'use strict';

    // ----------------------------
    // Helpers
    // ----------------------------
    function debounce(fn, delay) {
        var t;
        return function() {
            var ctx = this,
                args = arguments;
            clearTimeout(t);
            t = setTimeout(function() { fn.apply(ctx, args); }, delay);
        };
    }

    function escapeRegExp(str) {
        return str.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    }

    function highlightMatch(text, query) {
        if (!query) return text;
        var safe = escapeRegExp(query);
        var re = new RegExp('(' + safe + ')', 'gi');
        return text.replace(re, '<mark>$1</mark>');
    }

    // ----------------------------
    // XR DATE RANGE PICKER (NO DEPENDENCIES) - YOUR FINAL VERSION
    // ----------------------------
    function pad(n) { return String(n).padStart(2, '0'); }

    function startOfDay(d) {
        return new Date(d.getFullYear(), d.getMonth(), d.getDate(), 0, 0, 0, 0);
    }

    function endOfDay(d) {
        return new Date(d.getFullYear(), d.getMonth(), d.getDate(), 23, 59, 59, 999);
    }

    function addMonths(d, n) {
        return new Date(d.getFullYear(), d.getMonth() + n, 1);
    }

    function daysInMonth(y, m0) {
        return new Date(y, m0 + 1, 0).getDate();
    }

    function ymdKey(d) {
        return d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate());
    }

    function monthTitle(d) {
        return d.toLocaleString(undefined, { month: 'long', year: 'numeric' });
    }

    function labelDate(d) {
        return d.toLocaleDateString(undefined, { day: '2-digit', month: 'short', year: 'numeric' });
    }

    function clamp(val, min, max) { return Math.max(min, Math.min(val, max)); }

    function XRRangePicker(root) {
        this.root = root;
        this.trigger = root.querySelector('.xr-trigger');
        this.label = root.querySelector('.xr-label');
        this.startInput = root.querySelector('.xr-start-input');
        this.endInput = root.querySelector('.xr-end-input');

        this.popup = null;
        this.isOpen = false;

        // Default: TODAY to TODAY
        var now = new Date();
        this.start = startOfDay(now);
        this.end = endOfDay(now);

        // visible months
        this.viewMonth = new Date(now.getFullYear(), now.getMonth(), 1);

        // selection state
        this.pendingStart = null;
        this.pendingEnd = null;

        this._renderLabelAndHidden();
        this._bind();
    }

    XRRangePicker.prototype._bind = function() {
        var self = this;

        if (!this.trigger) return;

        this.trigger.addEventListener('click', function(e) {
            e.preventDefault();
            e.stopPropagation();
            self.toggle();
        });

        this.trigger.addEventListener('keydown', function(e) {
            if (e.key === 'Enter' || e.key === ' ') {
                e.preventDefault();
                self.toggle();
            }
            if (e.key === 'Escape') self.close();
        });

        document.addEventListener('click', function(e) {
            if (!self.isOpen) return;
            if (self.root.contains(e.target)) return;
            if (self.popup && self.popup.contains(e.target)) return;
            self.close();
        });

        // smooth position on resize/scroll while open
        window.addEventListener('resize', function() { if (self.isOpen) self._position(); });
        window.addEventListener('scroll', function() { if (self.isOpen) self._position(); }, true);
    };

    XRRangePicker.prototype.toggle = function() {
        if (this.isOpen) this.close();
        else this.open();
    };

    XRRangePicker.prototype.open = function() {
        if (this.isOpen) return;
        this.isOpen = true;
        this.trigger.setAttribute('aria-expanded', 'true');

        this._mount();
        this._renderAll();
        this._position();

        // Smooth open (next frame)
        var self = this;
        requestAnimationFrame(function() {
            if (self.popup) self.popup.classList.add('xr-open');
        });
    };

    XRRangePicker.prototype.close = function() {
        if (!this.isOpen) return;
        this.isOpen = false;
        this.trigger.setAttribute('aria-expanded', 'false');

        var popup = this.popup;
        this.popup = null;

        if (popup) {
            popup.classList.remove('xr-open');
            setTimeout(function() {
                try { popup.remove(); } catch (e) {}
            }, 180);
        }
    };

    XRRangePicker.prototype._mount = function() {
        var self = this;

        var popup = document.createElement('div');
        popup.className = 'xr-popup';
        popup.setAttribute('role', 'dialog');
        popup.setAttribute('aria-label', 'Date range picker');
        popup.tabIndex = -1;

        popup.innerHTML = `
      <div class="xr-head">
        <div class="xr-title">Select date range</div>
        <button type="button" class="xr-icon-btn" data-xr-act="close" aria-label="Close">✕</button>
      </div>

      <div class="xr-body">
        <div class="xr-shortcuts">
          <div class="xr-shortcuts-title">Shortcuts</div>
          <button type="button" class="xr-shortcut-btn" data-xr-short="today">Today</button>
          <button type="button" class="xr-shortcut-btn" data-xr-short="yesterday">Yesterday</button>
          <button type="button" class="xr-shortcut-btn" data-xr-short="last7">Last 7 Days</button>
          <button type="button" class="xr-shortcut-btn" data-xr-short="last30">Last 30 Days</button>
          <button type="button" class="xr-shortcut-btn" data-xr-short="thisMonth">This Month</button>
          <button type="button" class="xr-shortcut-btn" data-xr-short="lastMonth">Last Month</button>
        </div>

        <div class="xr-months">
          <div class="xr-cal" data-xr-cal="left"></div>
          <div class="xr-cal" data-xr-cal="right"></div>
        </div>
      </div>

      <div class="xr-footer">
        <div class="xr-range-text" data-xr-range-text></div>
        <div style="display:flex;gap:8px;align-items:center;">
          <button type="button" class="xr-btn" data-xr-act="clear">Clear</button>
          <button type="button" class="xr-btn xr-btn-primary" data-xr-act="apply">Apply</button>
        </div>
      </div>
    `;

        popup.addEventListener('click', function(e) { e.stopPropagation(); });

        popup.addEventListener('click', function(e) {
            var act = e.target && e.target.getAttribute('data-xr-act');
            if (act === 'close') return self.close();
            if (act === 'clear') return self._clear();
            if (act === 'apply') return self._apply();

            var shortcut = e.target && e.target.getAttribute('data-xr-short');
            if (shortcut) return self._applyShortcut(shortcut);

            var nav = e.target && e.target.getAttribute('data-xr-nav');
            if (nav) {
                self.viewMonth = addMonths(self.viewMonth, nav === 'prev' ? -1 : 1);
                self._renderCalendars();
                return;
            }

            var dayKey = e.target && e.target.getAttribute('data-xr-day');
            if (dayKey) self._pickDay(dayKey);
        });

        document.body.appendChild(popup);
        this.popup = popup;
    };

    XRRangePicker.prototype._position = function() {
        if (!this.popup || !this.trigger) return;

        var rect = this.trigger.getBoundingClientRect();
        var scrollX = window.pageXOffset || document.documentElement.scrollLeft || 0;
        var scrollY = window.pageYOffset || document.documentElement.scrollTop || 0;

        var left = rect.left + scrollX;
        var top = rect.bottom + scrollY + 8;

        this.popup.style.left = '0px';
        this.popup.style.top = '0px';
        var w = this.popup.offsetWidth;
        var h = this.popup.offsetHeight;

        var viewportRight = scrollX + window.innerWidth - 8;
        if (left + w > viewportRight) left = rect.right + scrollX - w;

        var viewportBottom = scrollY + window.innerHeight - 8;
        if (top + h > viewportBottom) {
            var above = rect.top + scrollY - h - 8;
            if (above >= scrollY + 8) top = above;
        }

        var viewportLeft = scrollX + 8;
        var viewportTop = scrollY + 8;
        left = clamp(left, viewportLeft, viewportRight - w);
        top = clamp(top, viewportTop, viewportBottom - h);

        this.popup.style.left = left + 'px';
        this.popup.style.top = top + 'px';
    };

    XRRangePicker.prototype._renderLabelAndHidden = function() {
        if (this.startInput) this.startInput.value = this.start.toISOString();
        if (this.endInput) this.endInput.value = this.end.toISOString();
        if (this.label) this.label.textContent = labelDate(this.start) + ' - ' + labelDate(this.end);
    };

    XRRangePicker.prototype._renderAll = function() {
        this._renderCalendars();
        this._renderRangeText(this.start, this.end);
    };

    XRRangePicker.prototype._renderRangeText = function(s, e) {
        if (!this.popup) return;
        var el = this.popup.querySelector('[data-xr-range-text]');
        if (!el) return;
        el.textContent = labelDate(s) + ' - ' + labelDate(e);
    };

    XRRangePicker.prototype._renderCalendars = function() {
        if (!this.popup) return;

        var leftMonth = new Date(this.viewMonth.getFullYear(), this.viewMonth.getMonth(), 1);
        var rightMonth = addMonths(leftMonth, 1);

        var leftEl = this.popup.querySelector('[data-xr-cal="left"]');
        var rightEl = this.popup.querySelector('[data-xr-cal="right"]');

        if (leftEl) leftEl.innerHTML = this._calendarHtml(leftMonth, true);
        if (rightEl) rightEl.innerHTML = this._calendarHtml(rightMonth, false);

        var preview = this._getPreviewRange();
        this._renderRangeText(preview.s, preview.e);
    };

    XRRangePicker.prototype._getPreviewRange = function() {
        if (this.pendingStart && !this.pendingEnd) {
            var s = this.pendingStart;
            var e = endOfDay(this.pendingStart);
            return { s: s, e: e };
        }
        if (this.pendingStart && this.pendingEnd) {
            return { s: this.pendingStart, e: this.pendingEnd };
        }
        return { s: this.start, e: this.end };
    };

    XRRangePicker.prototype._calendarHtml = function(monthDate, isLeft) {
        var y = monthDate.getFullYear();
        var m = monthDate.getMonth();
        var firstDow = new Date(y, m, 1).getDay();
        var dim = daysInMonth(y, m);

        var navLeft = isLeft ?
            `<button type="button" class="xr-icon-btn" data-xr-nav="prev" aria-label="Previous month">‹</button>` :
            `<span style="width:36px;display:inline-block;"></span>`;

        var navRight = !isLeft ?
            `<button type="button" class="xr-icon-btn" data-xr-nav="next" aria-label="Next month">›</button>` :
            `<span style="width:36px;display:inline-block;"></span>`;

        var header = `
      <div class="xr-cal-head">
        <div class="xr-nav">${navLeft}</div>
        <div class="xr-cal-title">${monthTitle(monthDate)}</div>
        <div class="xr-nav">${navRight}</div>
      </div>
    `;

        var dowRow = ['Su', 'Mo', 'Tu', 'We', 'Th', 'Fr', 'Sa']
            .map(function(d) { return `<div class="xr-dow">${d}</div>`; })
            .join('');

        var preview = this._getPreviewRange();
        var sKey = ymdKey(preview.s);
        var eKey = ymdKey(preview.e);

        var cells = [];
        for (var i = 0; i < firstDow; i++) {
            cells.push(`<div class="xr-day xr-muted">&nbsp;</div>`);
        }

        for (var d = 1; d <= dim; d++) {
            var dateObj = startOfDay(new Date(y, m, d));
            var key = ymdKey(dateObj);

            var cls = 'xr-day';
            if (key === sKey) cls += ' xr-start';
            if (key === eKey) cls += ' xr-end';

            var t = dateObj.getTime();
            var sT = startOfDay(preview.s).getTime();
            var eT = startOfDay(preview.e).getTime();

            if (t > sT && t < eT) cls += ' xr-inrange';

            cells.push(`<div class="${cls}" data-xr-day="${key}">${d}</div>`);
        }

        while (cells.length < 42) {
            cells.push(`<div class="xr-day xr-muted">&nbsp;</div>`);
        }

        return header + `<div class="xr-grid">${dowRow}${cells.join('')}</div>`;
    };

    XRRangePicker.prototype._pickDay = function(key) {
        var parts = key.split('-');
        var d = startOfDay(new Date(+parts[0], +parts[1] - 1, +parts[2]));

        if (!this.pendingStart || (this.pendingStart && this.pendingEnd)) {
            this.pendingStart = d;
            this.pendingEnd = null;
        } else {
            if (d.getTime() < this.pendingStart.getTime()) {
                this.pendingEnd = endOfDay(this.pendingStart);
                this.pendingStart = d;
            } else {
                this.pendingEnd = endOfDay(d);
            }
        }

        this._renderCalendars();
    };

    XRRangePicker.prototype._apply = function() {
        if (this.pendingStart && !this.pendingEnd) {
            this.start = startOfDay(this.pendingStart);
            this.end = endOfDay(this.pendingStart);
        } else if (this.pendingStart && this.pendingEnd) {
            this.start = startOfDay(this.pendingStart);
            this.end = endOfDay(this.pendingEnd);
        }

        this.pendingStart = null;
        this.pendingEnd = null;

        this._renderLabelAndHidden();
        this.close();
    };

    XRRangePicker.prototype._clear = function() {
        if (this.startInput) this.startInput.value = '';
        if (this.endInput) this.endInput.value = '';
        if (this.label) this.label.textContent = 'Select range';

        this.pendingStart = null;
        this.pendingEnd = null;

        this._renderCalendars();
    };

    XRRangePicker.prototype._applyShortcut = function(name) {
        var now = new Date();
        var s, e;

        if (name === 'today') {
            s = startOfDay(now);
            e = endOfDay(now);
        } else if (name === 'yesterday') {
            var y = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 1);
            s = startOfDay(y);
            e = endOfDay(y);
        } else if (name === 'last7') {
            var s7 = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 6);
            s = startOfDay(s7);
            e = endOfDay(now);
        } else if (name === 'last30') {
            var s30 = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 29);
            s = startOfDay(s30);
            e = endOfDay(now);
        } else if (name === 'thisMonth') {
            s = startOfDay(new Date(now.getFullYear(), now.getMonth(), 1));
            e = endOfDay(new Date(now.getFullYear(), now.getMonth(), daysInMonth(now.getFullYear(), now.getMonth())));
        } else if (name === 'lastMonth') {
            var lm = new Date(now.getFullYear(), now.getMonth() - 1, 1);
            s = startOfDay(lm);
            e = endOfDay(new Date(lm.getFullYear(), lm.getMonth(), daysInMonth(lm.getFullYear(), lm.getMonth())));
        } else {
            return;
        }

        this.start = s;
        this.end = e;
        this.pendingStart = null;
        this.pendingEnd = null;

        this.viewMonth = new Date(s.getFullYear(), s.getMonth(), 1);

        this._renderLabelAndHidden();
        this._renderCalendars();

        this.close();
    };

    function initAllXRPickers() {
        document.querySelectorAll('[data-xr-range]').forEach(function(el) {
            if (el.__xrPicker) return;
            el.__xrPicker = new XRRangePicker(el);
        });
    }

    // ----------------------------
    // Restaurant Dropdown (PER COMPONENT)
    // ----------------------------
    function initRestaurantDropdownForComponent($component) {
        var $menu = $component.find('.bm-restaurant-dropdown .dropdown-menu').first();
        if (!$menu.length) return;

        if ($menu.data('bmRestaurantInit')) return;
        $menu.data('bmRestaurantInit', true);

        var $search = $component.find('.bm-restaurantSearch').first();
        var $list = $component.find('.bm-restaurantList').first();
        var $selectAll = $component.find('.bm-selectAllRestaurants').first();
        var $clearBtn = $component.find('.bm-clearRestaurantsBtn').first();
        var $count = $component.find('.bm-selectedCount').first();
        var $hidden = $component.find('.bm-selectedRestaurantGuids').first();

        if (!$search.length || !$list.length) return;

        $menu.on('click', function(e) { e.stopPropagation(); });

        var $items = $list.find('.bm-option');

        var $existingNoResults = $list.find('.bm-noResults');
        var $noResults = $existingNoResults.length ?
            $existingNoResults.first() :
            $('<div class="text-muted small py-2 text-center bm-noResults" style="display:none;">No restaurants found</div>').appendTo($list);

        $items.each(function() {
            var $item = $(this);
            var $label = $item.find('.bm-option-text').first();
            if ($label.length && !$item.data('original')) $item.data('original', $label.text());
        });

        function updateHiddenAndCount() {
            var $checks = $component.find('.bm-restaurant-checkbox');
            var selected = $checks.filter(':checked');

            var allChecked = (selected.length === $checks.length && $checks.length > 0);
            if ($selectAll.is(':checked') || allChecked) {
                $hidden.val('all');
                $count.text('All selected');
                return;
            }

            var guids = [];
            selected.each(function() {
                var val = (this.value || '').trim();
                if (val) guids.push(val);
            });

            $hidden.val(guids.join(','));
            $count.text(guids.length ? (guids.length + ' selected') : 'None selected');
        }

        function filterRestaurants() {
            var q = ($search.val() || '').trim().toLowerCase();
            var visible = 0;

            $items.each(function() {
                var $item = $(this);
                var original = ($item.data('original') || '').toString();
                var show = (!q || original.toLowerCase().includes(q));

                if (show) {
                    $item.show();
                    $item.find('.bm-option-text').first().html(highlightMatch(original, q));
                    visible++;
                } else {
                    $item.hide();
                }
            });

            $noResults.toggle(visible === 0);
        }

        $search.on('input', debounce(filterRestaurants, 150));

        $selectAll.on('change', function() {
            var checked = $selectAll.is(':checked');
            $component.find('.bm-restaurant-checkbox').prop('checked', checked);
            updateHiddenAndCount();
        });

        $component.on('change', '.bm-restaurant-checkbox', function() {
            var $checks = $component.find('.bm-restaurant-checkbox');
            var allChecked = $checks.length && ($checks.filter(':checked').length === $checks.length);

            $selectAll.prop('checked', allChecked);
            updateHiddenAndCount();
        });

        $clearBtn.on('click', function() {
            $selectAll.prop('checked', false);
            $component.find('.bm-restaurant-checkbox').prop('checked', false);
            updateHiddenAndCount();
            filterRestaurants();
        });

        updateHiddenAndCount();
        filterRestaurants();
    }

    // ----------------------------
    // Init all components
    // ----------------------------
    function initAllBmFilters() {
        // XR pickers can exist anywhere
        initAllXRPickers();

        // Restaurant dropdown inside bm-filters blocks
        $('[data-component="bm-filters"]').each(function() {
            initRestaurantDropdownForComponent($(this));
        });
    }

    // ----------------------------
    // Document Ready
    // ----------------------------
    $(function() {
        initAllBmFilters();
    });

})();