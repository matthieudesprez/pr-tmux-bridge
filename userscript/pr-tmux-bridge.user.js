// ==UserScript==
// @name         PR → tmux bridge
// @namespace    https://github.com/matthieudesprez/pr-tmux-bridge
// @version      0.7.0
// @description  Jump from a GitHub PR or a Slack thread to its tmux session, or spawn a worktree session.
// @match        https://github.com/*/*/pull/*
// @match        https://app.slack.com/*
// @run-at       document-idle
// @grant        GM.xmlHttpRequest
// @grant        GM_xmlhttpRequest
// @connect      127.0.0.1
// @connect      localhost
// @updateURL    http://127.0.0.1:47811/userscript.js
// @downloadURL  http://127.0.0.1:47811/userscript.js
// ==/UserScript==

(() => {
	const DAEMON = "http://127.0.0.1:47811";
	// Injected by the daemon when served from /userscript.js. A literal "__TOKEN__"
	// means this copy was installed by hand — reinstall from the daemon URL.
	const TOKEN = "__TOKEN__";
	const BUTTON_ID = "pr-tmux-bridge-btn";
	const SPAWN_POLL_MS = 1500;
	const DOT_COLORS = {
		found: "#3fb950",
		absent: "#6e7681",
		pending: "#9e6a03",
		error: "#f85149",
	};

	function parsePr() {
		const match = location.pathname.match(/^\/([^/]+)\/([^/]+)\/pull\/(\d+)/);
		if (!match) return null;
		return { owner: match[1], repo: match[2], number: Number(match[3]) };
	}

	const gmRequest =
		typeof GM !== "undefined" && GM.xmlHttpRequest
			? GM.xmlHttpRequest.bind(GM)
			: typeof GM_xmlhttpRequest !== "undefined"
				? GM_xmlhttpRequest
				: null;

	function callDaemon(path) {
		const url = `${DAEMON}${path}`;
		if (!gmRequest) {
			return Promise.reject(
				new Error(
					"GM.xmlHttpRequest not available — set @grant GM.xmlHttpRequest in the userscript header",
				),
			);
		}
		return new Promise((resolve, reject) => {
			gmRequest({
				method: "GET",
				url,
				headers: { "X-PR-Tmux-Token": TOKEN },
				timeout: 15000,
				onload: (response) => {
					let body = null;
					try {
						body = JSON.parse(response.responseText);
					} catch {
						/* non-JSON body */
					}
					if (response.status < 200 || response.status >= 300) {
						const detail =
							(body && (body.error || body.stderr)) || response.responseText;
						const err = new Error(
							`daemon ${response.status}: ${detail || "(no body)"}`,
						);
						err.body = body;
						err.status = response.status;
						reject(err);
						return;
					}
					if (body === null) {
						reject(new Error(`invalid JSON from daemon`));
						return;
					}
					resolve(body);
				},
				onerror: () => reject(new Error(`network error contacting ${url}`)),
				ontimeout: () => reject(new Error(`timeout contacting ${url}`)),
			});
		});
	}

	if (location.host === "app.slack.com") {
		slackMain();
		return;
	}

	function setDot(button, state) {
		const dot = button.querySelector(".pr-tmux-dot");
		if (dot) dot.style.color = DOT_COLORS[state] || DOT_COLORS.absent;
	}

	const prKeyOf = (pr) => `${pr.owner}/${pr.repo}/${pr.number}`;
	let statusTimer = null;

	async function refreshStatus(button, pr) {
		const isCurrent = () => button.isConnected && button.dataset.prKey === prKeyOf(pr);
		if (!isCurrent()) return;
		clearTimeout(statusTimer);
		setDot(button, "pending");
		try {
			const data = await callDaemon(`/status/${prKeyOf(pr)}`);
			if (!isCurrent()) return;
			if (data.spawning) {
				button.title = `spawning a worktree for ${data.branch}, click to watch`;
				clearTimeout(statusTimer);
				statusTimer = setTimeout(() => refreshStatus(button, pr), SPAWN_POLL_MS);
			} else if (data.found) {
				setDot(button, "found");
				button.title = `tmux session exists for ${data.branch}, click to jump`;
			} else if (data.error) {
				setDot(button, "error");
				button.title = `spawning ${data.branch} failed: ${data.error}. Click to retry`;
			} else {
				setDot(button, "absent");
				button.title = `no session for ${data.branch}, click to spawn a worktree`;
			}
		} catch (err) {
			if (!isCurrent()) return;
			setDot(button, "error");
			button.title = `pr-tmux-bridge: ${err.message}`;
		}
	}

	async function onClick(event) {
		event.preventDefault();
		const pr = parsePr();
		if (!pr) return;
		const button = event.currentTarget;
		const label = button.querySelector(".pr-tmux-label");
		const original = label.textContent;
		button.disabled = true;
		label.textContent = "…";
		try {
			await callDaemon(`/open-pr/${prKeyOf(pr)}`);
		} catch (err) {
			alert(`pr-tmux-bridge: ${err.message}`);
		} finally {
			button.disabled = false;
			label.textContent = original;
			refreshStatus(document.getElementById(BUTTON_ID) || button, pr);
		}
	}

	function buildButton() {
		const button = document.createElement("button");
		button.id = BUTTON_ID;
		button.type = "button";

		const dot = document.createElement("span");
		dot.className = "pr-tmux-dot";
		dot.textContent = "●";
		dot.style.marginRight = "5px";
		dot.style.color = DOT_COLORS.absent;
		button.appendChild(dot);

		const label = document.createElement("span");
		label.className = "pr-tmux-label";
		label.textContent = "tmux";
		button.appendChild(label);

		button.addEventListener("click", onClick);
		return button;
	}

	// The sticky bar of the new PR page holds "Merge status" and "Submit review".
	// Returns the child of that bar the button goes before, or null when the
	// page has no such bar (logged out, classic layout).
	function stickyBarAnchor() {
		const buttons = [...document.querySelectorAll("button")];
		const review = buttons.find((element) =>
			/^(Submit review|Review changes)/.test(element.textContent.trim()),
		);
		if (!review) return null;
		const merge = buttons.find((element) =>
			/^Merge status/.test(element.textContent.trim()),
		);
		let anchor = merge || review.closest('[class*="ButtonGroup"]') || review;
		const bar = merge ? commonAncestor(merge, review) : anchor.parentElement;
		if (!bar) return null;
		while (anchor.parentElement !== bar) anchor = anchor.parentElement;
		return anchor;
	}

	function commonAncestor(first, second) {
		for (let node = first.parentElement; node; node = node.parentElement) {
			if (node.contains(second)) return node;
		}
		return null;
	}

	function placeInStickyBar(button, anchor) {
		if (anchor.previousElementSibling !== button) anchor.before(button);
		const gap = Number.parseFloat(getComputedStyle(anchor.parentElement).columnGap) || 0;
		button.className = "btn";
		button.style.cssText = gap > 0 ? "" : "margin-right: 8px;";
		button.dataset.placement = "sticky";
	}

	function placeInHeader(button, target) {
		if (button.parentElement !== target) target.appendChild(button);
		button.className = "btn btn-sm";
		button.style.cssText = "margin-left: 8px;";
		button.dataset.placement = "header";
	}

	function inject() {
		const pr = parsePr();
		if (!pr) return;
		const prKey = prKeyOf(pr);

		let button = document.getElementById(BUTTON_ID);
		if (button?.dataset.placement !== "sticky") {
			const anchor = stickyBarAnchor();
			const target =
				document.querySelector(".gh-header-actions") ||
				document.querySelector('[data-component="PH_Actions"]') ||
				document.querySelector(".gh-header-title");
			if (!anchor && (button || !target)) return;
			button ??= buildButton();
			if (anchor) placeInStickyBar(button, anchor);
			else placeInHeader(button, target);
		}

		if (button.dataset.prKey !== prKey) {
			button.dataset.prKey = prKey;
			refreshStatus(button, pr);
		}
	}

	function slackMain() {
		const ITEM_CLASS = "pr-tmux-bridge-slack-item";
		const TOOLBAR_CLASS = "pr-tmux-bridge-slack-toolbar";
		const MORE_ACTIONS_SELECTOR = '[data-qa="more_message_actions"], button[aria-label="More actions"]';
		// Activity, DMs and Later rows have their own "More actions" button, next to
		// the one that clears the row. The icon stays out of those lists.
		const SIDE_LIST_SELECTOR = ".p-activity_ia4_list_container, .p-view_sidebar";
		const STATUS_CACHE_MS = 10000;
		const statusCache = new Map();
		const MESSAGE_SELECTOR =
			'[data-qa="message_container"], [data-msg-ts], .c-message_kit__background, [role="listitem"]';
		const MENU_OPEN_WINDOW_MS = 3000;
		let hoveredMessage = null;
		let clickedMessage = null;
		let clickedAt = 0;

		const menuIsOpen = () => document.querySelector('[role="menu"]') !== null;

		document.addEventListener(
			"mouseover",
			(event) => {
				if (menuIsOpen() || !(event.target instanceof Element)) return;
				const message = event.target.closest(MESSAGE_SELECTOR);
				if (message) hoveredMessage = message;
			},
			true,
		);

		const rememberMessage = (event) => {
			if (!(event.target instanceof Element)) return;
			if (event.target.closest('[role="menu"]')) return;
			clickedMessage = event.target.closest(MESSAGE_SELECTOR) || hoveredMessage;
			clickedAt = Date.now();
		};
		document.addEventListener("pointerdown", rememberMessage, true);
		document.addEventListener("contextmenu", rememberMessage, true);

		function parseArchiveLink(anchor) {
			if (!anchor) return null;
			const url = new URL(anchor.getAttribute("href"), location.href);
			const match = url.pathname.match(/\/archives\/([A-Z0-9]+)\/p(\d{10})(\d{6})/);
			if (!match || !url.host.endsWith(".slack.com")) return null;
			return {
				origin: url.origin,
				channel: match[1],
				ts: `${match[2]}.${match[3]}`,
				threadTs: url.searchParams.get("thread_ts"),
			};
		}

		function threadFromLocation() {
			const match = location.pathname.match(/\/thread\/([A-Z0-9]+)-(\d{10}\.\d{6})/);
			return match ? { channel: match[1], threadTs: match[2] } : null;
		}

		function messageInfo(message) {
			const holder = message.closest("[data-msg-ts]") || message.querySelector("[data-msg-ts]");
			const link = parseArchiveLink(
				message.querySelector("a.c-timestamp[href*='/archives/']") ||
					message.querySelector("a[href*='/archives/']"),
			);
			const channel = holder?.getAttribute("data-msg-channel-id") || link?.channel;
			const ts = holder?.getAttribute("data-msg-ts") || link?.ts;
			if (!channel || !ts) return null;
			const inThreadPane = message.closest('[data-qa="threads_flexpane"], .p-flexpane, .p-threads_flexpane');
			const openThread = threadFromLocation();
			const threadTs =
				link?.threadTs ||
				(inThreadPane && openThread && openThread.channel === channel ? openThread.threadTs : ts);
			const permalink = link
				? `${link.origin}/archives/${channel}/p${threadTs.replace(".", "")}`
				: "";
			const text =
				message.querySelector('[data-qa="message-text"], .p-rich_text_section, .c-message__body')
					?.textContent || "";
			const slug = text.trim().split(/\s+/).slice(0, 6).join(" ");
			return { channel, threadTs, permalink, slug };
		}

		function setText(root, from, to) {
			const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
			for (let node = walker.nextNode(); node; node = walker.nextNode()) {
				if (node.textContent.trim() === from) node.textContent = to;
			}
		}

		function buildItem(copyRow, copyItem, info) {
			const row = copyRow.cloneNode(true);
			for (const element of [row, ...row.querySelectorAll("*")]) {
				element.removeAttribute("id");
				for (const name of [...element.classList]) {
					if (/highlight|hover|active|selected|focus/.test(name)) element.classList.remove(name);
				}
			}
			const item = row.matches('[role="menuitem"]') ? row : row.querySelector('[role="menuitem"]');
			setText(row, copyItem.textContent.match(/Copy link/)[0], "tmux");
			setText(row, "L", "");
			const dot = document.createElement("span");
			dot.textContent = "●";
			dot.style.color = DOT_COLORS.pending;
			dot.style.width = "20px";
			dot.style.display = "inline-block";
			dot.style.textAlign = "center";
			const icon = row.querySelector("svg");
			if (icon) icon.replaceWith(dot);
			row.classList.add(ITEM_CLASS);
			item.addEventListener("mouseenter", () => {
				item.style.background = "rgba(29, 155, 209, 0.35)";
			});
			item.addEventListener("mouseleave", () => {
				item.style.background = "";
			});
			const refresh = () =>
				showStatus(info, item, (color, title) => {
					dot.style.color = color;
					item.title = title;
				});
			item.addEventListener("click", (event) => onSlackClick(event, info, refresh), true);
			refresh();
			return row;
		}

		function threadStatus(info) {
			const key = `${info.channel}/${info.threadTs}`;
			const cached = statusCache.get(key);
			if (cached && Date.now() - cached.at < STATUS_CACHE_MS) return cached.promise;
			const promise = callDaemon(`/slack/status/${key}`);
			statusCache.set(key, { at: Date.now(), promise });
			promise.catch(() => statusCache.delete(key));
			return promise;
		}

		function showStatus(info, element, apply) {
			threadStatus(info)
				.then((data) => {
					if (data.spawning) {
						statusCache.delete(`${info.channel}/${info.threadTs}`);
						apply(DOT_COLORS.pending, "tmux: spawning a session, click to watch");
						setTimeout(() => {
							if (element.isConnected) showStatus(info, element, apply);
						}, SPAWN_POLL_MS);
					} else if (data.found) {
						apply(DOT_COLORS.found, `tmux: jump to ${data.session}`);
					} else if (data.error) {
						apply(DOT_COLORS.error, `tmux: spawning failed: ${data.error}. Click to retry`);
					} else {
						apply(DOT_COLORS.absent, "tmux: no session for this thread, click to spawn one");
					}
				})
				.catch((err) => apply(DOT_COLORS.error, `pr-tmux-bridge: ${err.message}`));
		}

		function buildToolbarButton(moreButton, info) {
			const button = moreButton.cloneNode(false);
			for (const name of ["id", "data-qa", "aria-haspopup", "aria-expanded", "aria-describedby"]) {
				button.removeAttribute(name);
			}
			for (const name of [...button.classList]) {
				if (/highlight|hover|active|selected|focus/.test(name)) button.classList.remove(name);
			}
			button.classList.add(TOOLBAR_CLASS);
			button.setAttribute("aria-label", "Open in tmux");
			button.innerHTML =
				'<svg viewBox="0 0 20 20" width="18" height="18" fill="none" stroke="currentColor" ' +
				'stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
				'<rect x="2.5" y="3.5" width="15" height="13" rx="2"/><path d="M6 8l2.5 2L6 12M10.5 12.5h3.5"/></svg>';
			const refresh = () =>
				showStatus(info, button, (color, title) => {
					button.style.color = color === DOT_COLORS.absent ? "" : color;
					button.title = title;
				});
			button.addEventListener("click", (event) => onSlackClick(event, info, refresh), true);
			refresh();
			return button;
		}

		function injectIntoToolbars() {
			for (const moreButton of document.querySelectorAll(MORE_ACTIONS_SELECTOR)) {
				if (moreButton.classList.contains(TOOLBAR_CLASS)) continue;
				if (moreButton.closest(SIDE_LIST_SELECTOR)) continue;
				const wrapper = moreButton.parentElement;
				if (!wrapper) continue;
				const anchor = wrapper.children.length === 1 && wrapper.parentElement ? wrapper : moreButton;
				if (anchor.parentElement.querySelector(`.${TOOLBAR_CLASS}`)) continue;
				const isMessageToolbar = moreButton.matches('[data-qa="more_message_actions"]');
				const message = moreButton.closest(MESSAGE_SELECTOR) || (isMessageToolbar ? hoveredMessage : null);
				const info = message && messageInfo(message);
				if (!info) continue;
				anchor.before(buildToolbarButton(moreButton, info));
			}
		}

		function closeMenu() {
			const target = document.activeElement || document.body;
			target.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", code: "Escape", keyCode: 27, bubbles: true }));
		}

		async function onSlackClick(event, info, refresh) {
			event.preventDefault();
			event.stopPropagation();
			if (menuIsOpen()) closeMenu();
			const query = new URLSearchParams({ slug: info.slug, permalink: info.permalink });
			try {
				await callDaemon(`/slack/open/${info.channel}/${info.threadTs}?${query}`);
			} catch (err) {
				alert(`pr-tmux-bridge: ${err.message}`);
			}
			statusCache.delete(`${info.channel}/${info.threadTs}`);
			refresh();
		}

		function injectIntoMenus() {
			if (!clickedMessage || Date.now() - clickedAt > MENU_OPEN_WINDOW_MS) return;
			for (const menu of document.querySelectorAll('[role="menu"]')) {
				if (menu.querySelector(`.${ITEM_CLASS}`)) continue;
				const copyItem = [...menu.querySelectorAll('[role="menuitem"]')].find((element) =>
					/^\s*Copy link/.test(element.textContent),
				);
				if (!copyItem) continue;
				const info = messageInfo(clickedMessage);
				if (!info) continue;
				const parent = copyItem.parentElement;
				const copyRow = parent?.getAttribute("role") === "presentation" ? parent : copyItem;
				copyRow.after(buildItem(copyRow, copyItem, info));
			}
		}

		new MutationObserver(() => {
			injectIntoMenus();
			injectIntoToolbars();
		}).observe(document.body, { childList: true, subtree: true });
	}

	// Finding the sticky bar scans every button, so batch the mutations of a
	// re-render into one pass.
	let injectTimer = null;
	const observer = new MutationObserver(() => {
		if (injectTimer) return;
		injectTimer = setTimeout(() => {
			injectTimer = null;
			inject();
		}, 150);
	});
	observer.observe(document.body, { childList: true, subtree: true });
	inject();
})();
