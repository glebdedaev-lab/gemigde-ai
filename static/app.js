(() => {
  const STORAGE_KEY = "ai_chat_tg_conversations_v1";
  const USERNAME_KEY = "ai_chat_tg_username_v1";
  const THEME_KEY = "gemigde_theme_v1";

  const sidebar = document.getElementById("sidebar");
  const sidebarOverlay = document.getElementById("sidebarOverlay");
  const menuBtn = document.getElementById("menuBtn");
  const newChatBtn = document.getElementById("newChatBtn");
  const clearChatBtn = document.getElementById("clearChatBtn");
  const userBox = document.getElementById("userBox");
  const userNameInput = document.getElementById("userNameInput");
  const chatListEl = document.getElementById("chatList");
  const currentChatTitle = document.getElementById("currentChatTitle");
  const messagesContainer = document.getElementById("messagesContainer");
  const welcomeScreen = document.getElementById("welcomeScreen");
  const messagesList = document.getElementById("messagesList");
  const chatForm = document.getElementById("chatForm");
  const messageInput = document.getElementById("messageInput");
  const sendBtn = document.getElementById("sendBtn");
  const modelBadge = document.getElementById("modelBadge");
  const setupBanner = document.getElementById("setupBanner");
  const toastEl = document.getElementById("toast");

  const authGate = document.getElementById("authGate");
  const authSubtitle = document.getElementById("authSubtitle");
  const tabRegister = document.getElementById("tabRegister");
  const tabLogin = document.getElementById("tabLogin");
  const registerForm = document.getElementById("registerForm");
  const regNameField = document.getElementById("regNameField");
  const regNameInput = document.getElementById("regNameInput");
  const regEmailInput = document.getElementById("regEmailInput");
  const regPasswordInput = document.getElementById("regPasswordInput");
  const regSubmitBtn = document.getElementById("regSubmitBtn");
  const googleDivider = document.getElementById("googleDivider");
  const googleSignInBtn = document.getElementById("googleSignInBtn");
  const authError = document.getElementById("authError");
  const userProfileFooter = document.getElementById("userProfileFooter");
  const profileAvatar = document.getElementById("profileAvatar");
  const profileInitials = document.getElementById("profileInitials");
  const profileName = document.getElementById("profileName");
  const profileEmail = document.getElementById("profileEmail");
  const logoutBtn = document.getElementById("logoutBtn");
  const themeToggleBtns = document.querySelectorAll(".theme-toggle-btn");

  let conversations = loadConversations();
  let activeId = conversations[0]?.id || createConversation().id;
  let isSending = false;
  let toastTimer = null;
  let authRequired = false;
  let googleClientId = null;
  let currentUser = null;
  let gsiInitialized = false;

  userNameInput.value = localStorage.getItem(USERNAME_KEY) || "";
  userNameInput.addEventListener("input", () => {
    localStorage.setItem(USERNAME_KEY, userNameInput.value.trim());
  });

  function generateId() {
    return "s_" + Math.random().toString(36).slice(2, 10) + Date.now().toString(36).slice(-4);
  }

  function loadConversations() {
    try {
      const raw = localStorage.getItem(STORAGE_KEY);
      if (!raw) return [];
      const parsed = JSON.parse(raw);
      return Array.isArray(parsed) ? parsed : [];
    } catch {
      return [];
    }
  }

  function saveConversations() {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(conversations));
  }

  function createConversation() {
    const conv = {
      id: generateId(),
      title: "Новый чат",
      messages: [],
      createdAt: Date.now(),
    };
    conversations.unshift(conv);
    saveConversations();
    return conv;
  }

  function getActiveConversation() {
    let conv = conversations.find((c) => c.id === activeId);
    if (!conv) {
      conv = createConversation();
      activeId = conv.id;
    }
    return conv;
  }

  function showToast(text) {
    toastEl.textContent = text;
    toastEl.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => {
      toastEl.hidden = true;
    }, 3200);
  }

  function escapeHtml(str) {
    return str
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function formatInline(raw) {
    let text = escapeHtml(raw);
    text = text.replace(/`([^`\n]+)`/g, "<code>$1</code>");
    text = text.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    text = text.replace(/\*([^*\n]+)\*/g, "<em>$1</em>");
    return text;
  }

  function renderMarkdown(rawText) {
    const codeBlocks = [];
    const text = rawText.replace(/```([a-zA-Z0-9_+-]*)\n([\s\S]*?)```/g, (_, lang, code) => {
      const idx = codeBlocks.length;
      codeBlocks.push({ lang: lang || "code", code: code.replace(/\n$/, "") });
      return `\n@@CODEBLOCK_${idx}@@\n`;
    });

    const lines = text.split("\n");
    let html = "";
    let inUl = false;
    let inOl = false;

    const closeLists = () => {
      if (inUl) { html += "</ul>"; inUl = false; }
      if (inOl) { html += "</ol>"; inOl = false; }
    };

    for (const line of lines) {
      const trimmed = line.trim();
      if (/^@@CODEBLOCK_\d+@@$/.test(trimmed)) {
        closeLists();
        html += trimmed;
        continue;
      }
      if (/^###\s+/.test(trimmed)) {
        closeLists();
        html += `<h3>${formatInline(trimmed.replace(/^###\s+/, ""))}</h3>`;
      } else if (/^##\s+/.test(trimmed)) {
        closeLists();
        html += `<h2>${formatInline(trimmed.replace(/^##\s+/, ""))}</h2>`;
      } else if (/^#\s+/.test(trimmed)) {
        closeLists();
        html += `<h1>${formatInline(trimmed.replace(/^#\s+/, ""))}</h1>`;
      } else if (/^[-*•]\s+/.test(trimmed)) {
        if (inOl) { html += "</ol>"; inOl = false; }
        if (!inUl) { html += "<ul>"; inUl = true; }
        html += `<li>${formatInline(trimmed.replace(/^[-*•]\s+/, ""))}</li>`;
      } else if (/^\d+\.\s+/.test(trimmed)) {
        if (inUl) { html += "</ul>"; inUl = false; }
        if (!inOl) { html += "<ol>"; inOl = true; }
        html += `<li>${formatInline(trimmed.replace(/^\d+\.\s+/, ""))}</li>`;
      } else if (trimmed === "") {
        closeLists();
      } else {
        closeLists();
        html += `<p>${formatInline(line)}</p>`;
      }
    }
    closeLists();

    html = html.replace(/@@CODEBLOCK_(\d+)@@/g, (_, idxStr) => {
      const block = codeBlocks[Number(idxStr)];
      const safeLang = escapeHtml(block.lang);
      const safeCode = escapeHtml(block.code);
      return `
        <div class="code-block-wrap">
          <div class="code-block-header">
            <span>${safeLang}</span>
            <button type="button" class="code-copy-btn" data-copy-idx="${idxStr}">Копировать</button>
          </div>
          <pre><code>${safeCode}</code></pre>
        </div>
      `;
    });

    return { html, codeBlocks };
  }

  function renderSidebar() {
    chatListEl.innerHTML = "";
    for (const conv of conversations) {
      const item = document.createElement("div");
      item.className = "chat-item" + (conv.id === activeId ? " active" : "");

      const titleSpan = document.createElement("span");
      titleSpan.className = "chat-item-title";
      titleSpan.textContent = conv.title;
      item.appendChild(titleSpan);

      const delBtn = document.createElement("button");
      delBtn.className = "chat-item-del";
      delBtn.type = "button";
      delBtn.title = "Удалить чат";
      delBtn.textContent = "×";
      delBtn.addEventListener("click", (e) => {
        e.stopPropagation();
        conversations = conversations.filter((c) => c.id !== conv.id);
        if (activeId === conv.id) {
          activeId = conversations[0]?.id || createConversation().id;
        }
        saveConversations();
        renderAll();
      });
      item.appendChild(delBtn);

      item.addEventListener("click", () => {
        activeId = conv.id;
        closeMobileSidebar();
        renderAll();
      });

      chatListEl.appendChild(item);
    }
  }

  function createMessageElement(msg) {
    const row = document.createElement("div");
    row.className = `msg-row ${msg.role}` + (msg.isError ? " error" : "");

    if (msg.role === "assistant") {
      const avatar = document.createElement("div");
      avatar.className = "msg-avatar";
      avatar.textContent = "✦";
      row.appendChild(avatar);
    }

    const wrap = document.createElement("div");
    wrap.style.maxWidth = "100%";
    wrap.style.minWidth = "0";
    if (msg.role === "assistant") {
      wrap.style.flex = "1";
    }

    const bubble = document.createElement("div");
    bubble.className = "msg-bubble";

    if (msg.role === "user") {
      bubble.textContent = msg.content;
    } else if (msg.isError) {
      bubble.textContent = msg.content;
    } else {
      const { html, codeBlocks } = renderMarkdown(msg.content);
      bubble.innerHTML = html;
      bubble.querySelectorAll(".code-copy-btn").forEach((btn) => {
        btn.addEventListener("click", async () => {
          const idx = Number(btn.dataset.copyIdx);
          try {
            await navigator.clipboard.writeText(codeBlocks[idx].code);
            btn.textContent = "Скопировано!";
            setTimeout(() => (btn.textContent = "Копировать"), 1500);
          } catch {
            showToast("Не удалось скопировать код");
          }
        });
      });
    }

    wrap.appendChild(bubble);

    if (msg.role === "assistant" && !msg.isError) {
      const meta = document.createElement("div");
      meta.className = "msg-meta";

      const copyBtn = document.createElement("button");
      copyBtn.type = "button";
      copyBtn.className = "msg-copy-btn";
      copyBtn.textContent = "Копировать ответ";
      copyBtn.addEventListener("click", async () => {
        try {
          await navigator.clipboard.writeText(msg.content);
          showToast("Ответ скопирован");
        } catch {
          showToast("Не удалось скопировать");
        }
      });
      meta.appendChild(copyBtn);
      wrap.appendChild(meta);
    }

    row.appendChild(wrap);
    return row;
  }

  function renderMessages() {
    const conv = getActiveConversation();
    currentChatTitle.textContent = conv.title;
    messagesList.innerHTML = "";

    if (conv.messages.length === 0) {
      welcomeScreen.hidden = false;
    } else {
      welcomeScreen.hidden = true;
      for (const msg of conv.messages) {
        messagesList.appendChild(createMessageElement(msg));
      }
    }
    scrollToBottom();
  }

  function renderAll() {
    renderSidebar();
    renderMessages();
  }

  function scrollToBottom() {
    messagesContainer.scrollTop = messagesContainer.scrollHeight;
  }

  function addTypingIndicator() {
    const row = document.createElement("div");
    row.className = "msg-row assistant";
    row.id = "typingIndicator";
    row.innerHTML = `
      <div class="msg-avatar">✦</div>
      <div class="msg-bubble">
        <div class="typing-dots"><span></span><span></span><span></span></div>
      </div>
    `;
    messagesList.appendChild(row);
    scrollToBottom();
  }

  function removeTypingIndicator() {
    const el = document.getElementById("typingIndicator");
    if (el) el.remove();
  }

  async function sendMessage(text) {
    const trimmed = text.trim();
    if (!trimmed || isSending) return;

    const conv = getActiveConversation();
    const historyToSend = conv.messages
      .filter((m) => !m.isError)
      .map((m) => ({ role: m.role, content: m.content }));

    if (conv.messages.length === 0) {
      conv.title = trimmed.slice(0, 38) + (trimmed.length > 38 ? "…" : "");
    }

    conv.messages.push({ role: "user", content: trimmed });
    saveConversations();

    messageInput.value = "";
    autoResizeTextarea();
    updateSendState();
    renderAll();

    isSending = true;
    updateSendState();
    addTypingIndicator();

    try {
      const resp = await fetch("/api/chat", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          session_id: conv.id,
          user_name: userNameInput.value.trim() || "Гость",
          message: trimmed,
          history: historyToSend,
        }),
      });

      const data = await resp.json();
      removeTypingIndicator();

      if (resp.status === 401) {
        currentUser = null;
        updateAuthUI();
        conv.messages.pop();
        return;
      }

      if (!resp.ok) {
        conv.messages.push({
          role: "assistant",
          content: data.error || "Произошла ошибка при получении ответа.",
          isError: true,
        });
      } else {
        conv.messages.push({
          role: "assistant",
          content: data.answer,
          telegramSent: Boolean(data.telegram_sent),
          telegramError: data.telegram_error || null,
        });
      }
    } catch (err) {
      removeTypingIndicator();
      conv.messages.push({
        role: "assistant",
        content: "Не удалось связаться с сервером. Убедитесь, что app.py запущен.",
        isError: true,
      });
    } finally {
      isSending = false;
      saveConversations();
      renderAll();
      updateSendState();
      messageInput.focus();
    }
  }

  function autoResizeTextarea() {
    messageInput.style.height = "auto";
    messageInput.style.height = Math.min(messageInput.scrollHeight, 180) + "px";
  }

  function updateSendState() {
    sendBtn.disabled = isSending || messageInput.value.trim().length === 0;
  }

  async function refreshHealth() {
    try {
      const resp = await fetch("/api/health");
      const data = await resp.json();
      modelBadge.textContent = data.model || "Gemini";
      setupBanner.hidden = true;
    } catch {
      // ignore
    }
  }

  function closeMobileSidebar() {
    sidebar.classList.remove("open");
    sidebarOverlay.hidden = true;
  }

  menuBtn.addEventListener("click", () => {
    sidebar.classList.add("open");
    sidebarOverlay.hidden = false;
  });

  sidebarOverlay.addEventListener("click", closeMobileSidebar);

  newChatBtn.addEventListener("click", () => {
    const conv = createConversation();
    activeId = conv.id;
    closeMobileSidebar();
    renderAll();
    messageInput.focus();
  });

  clearChatBtn.addEventListener("click", () => {
    const conv = getActiveConversation();
    conv.messages = [];
    conv.title = "Новый чат";
    saveConversations();
    renderAll();
  });

  document.querySelectorAll(".starter-card").forEach((card) => {
    card.addEventListener("click", () => {
      const prompt = card.dataset.prompt;
      if (prompt) sendMessage(prompt);
    });
  });

  messageInput.addEventListener("input", () => {
    autoResizeTextarea();
    updateSendState();
  });

  messageInput.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      if (!sendBtn.disabled) {
        sendMessage(messageInput.value);
      }
    }
  });

  chatForm.addEventListener("submit", (e) => {
    e.preventDefault();
    sendMessage(messageInput.value);
  });

  function showAuthError(msg) {
    if (!msg) {
      authError.hidden = true;
      authError.textContent = "";
      return;
    }
    authError.textContent = msg;
    authError.hidden = false;
  }

  async function handleGoogleCredential(response) {
    showAuthError("");
    try {
      const resp = await fetch("/api/auth/google", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ credential: response.credential }),
      });
      const data = await resp.json();
      if (!resp.ok || !data.ok) {
        showAuthError(data.error || "Не удалось выполнить вход через Google.");
        return;
      }
      currentUser = data.user;
      updateAuthUI();
      showToast("Вы вошли как " + (currentUser.name || currentUser.email));
    } catch {
      showAuthError("Ошибка соединения с сервером. Попробуйте ещё раз.");
    }
  }

  function renderGoogleButton() {
    if (!googleClientId) return;
    if (!window.google || !window.google.accounts || !window.google.accounts.id) {
      setTimeout(renderGoogleButton, 200);
      return;
    }
    if (!gsiInitialized) {
      window.google.accounts.id.initialize({
        client_id: googleClientId,
        callback: handleGoogleCredential,
      });
      gsiInitialized = true;
    }
    googleSignInBtn.innerHTML = "";
    window.google.accounts.id.renderButton(googleSignInBtn, {
      theme: "outline",
      size: "large",
      shape: "pill",
      text: "signin_with",
      locale: "ru",
      width: 280,
    });
  }

  function applyTheme(theme) {
    const mode = theme === "light" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", mode);
    try {
      localStorage.setItem(THEME_KEY, mode);
    } catch {}
    const icon = mode === "dark" ? "☀️" : "🌙";
    const label = mode === "dark" ? "Светлая" : "Тёмная";
    themeToggleBtns.forEach((btn) => {
      const iconEl = btn.querySelector(".theme-icon");
      const labelEl = btn.querySelector(".theme-label");
      if (iconEl) iconEl.textContent = icon;
      if (labelEl) labelEl.textContent = label;
    });
  }

  themeToggleBtns.forEach((btn) => {
    btn.addEventListener("click", () => {
      const current = document.documentElement.getAttribute("data-theme") || "dark";
      applyTheme(current === "dark" ? "light" : "dark");
    });
  });

  function getInitials(name, email) {
    const src = (name || email || "G").trim();
    const parts = src.split(/\s+/).filter(Boolean);
    if (parts.length >= 2) {
      return (parts[0][0] + parts[1][0]).toUpperCase();
    }
    return src.slice(0, 2).toUpperCase();
  }

  function updateAuthUI() {
    if (authRequired) {
      userBox.hidden = true;
      if (currentUser) {
        authGate.hidden = true;
        userProfileFooter.hidden = false;
        profileName.textContent = currentUser.name || "Пользователь";
        profileEmail.textContent = currentUser.email || "";
        if (currentUser.picture) {
          profileAvatar.src = currentUser.picture;
          profileAvatar.hidden = false;
          profileInitials.hidden = true;
        } else {
          profileAvatar.hidden = true;
          profileInitials.textContent = getInitials(currentUser.name, currentUser.email);
          profileInitials.hidden = false;
        }
      } else {
        userProfileFooter.hidden = true;
        authGate.hidden = false;
        if (googleClientId) {
          googleDivider.hidden = false;
          googleSignInBtn.hidden = false;
          renderGoogleButton();
        } else {
          googleDivider.hidden = true;
          googleSignInBtn.hidden = true;
        }
      }
    } else {
      userBox.hidden = false;
      userProfileFooter.hidden = true;
      authGate.hidden = true;
    }
  }

  let authMode = "register";

  function setAuthMode(mode) {
    authMode = mode;
    showAuthError("");
    const isReg = mode === "register";
    tabRegister.classList.toggle("active", isReg);
    tabLogin.classList.toggle("active", !isReg);
    tabRegister.setAttribute("aria-selected", String(isReg));
    tabLogin.setAttribute("aria-selected", String(!isReg));
    regNameField.hidden = !isReg;
    regNameInput.required = isReg;
    regPasswordInput.autocomplete = isReg ? "new-password" : "current-password";
    authSubtitle.textContent = isReg
      ? "Создайте аккаунт gemigde.ai, чтобы начать общение с ИИ."
      : "Войдите в свой аккаунт gemigde.ai.";
    regSubmitBtn.textContent = isReg ? "Создать аккаунт" : "Войти";
  }

  tabRegister.addEventListener("click", () => setAuthMode("register"));
  tabLogin.addEventListener("click", () => setAuthMode("login"));

  registerForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    showAuthError("");
    const isReg = authMode === "register";
    const name = regNameInput.value.trim();
    const email = regEmailInput.value.trim();
    const password = regPasswordInput.value;

    if ((isReg && !name) || !email || !password) {
      showAuthError("Пожалуйста, заполните все поля.");
      return;
    }

    regSubmitBtn.disabled = true;
    regSubmitBtn.textContent = isReg ? "Создание…" : "Вход…";
    try {
      const endpoint = isReg ? "/api/auth/register" : "/api/auth/login";
      const payload = isReg ? { name, email, password } : { email, password };
      const resp = await fetch(endpoint, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const data = await resp.json();
      if (!resp.ok || !data.ok) {
        showAuthError(data.error || "Ошибка авторизации.");
        return;
      }
      currentUser = data.user;
      regPasswordInput.value = "";
      updateAuthUI();
      showToast("Добро пожаловать, " + currentUser.name + "!");
      messageInput.focus();
    } catch {
      showAuthError("Ошибка соединения с сервером. Попробуйте ещё раз.");
    } finally {
      regSubmitBtn.disabled = false;
      regSubmitBtn.textContent = isReg ? "Создать аккаунт" : "Войти";
    }
  });

  async function initAuth() {
    try {
      const resp = await fetch("/api/auth/me");
      const data = await resp.json();
      authRequired = Boolean(data.auth_required);
      googleClientId = data.google_client_id || null;
      currentUser = data.user || null;
    } catch {
      authRequired = false;
    }
    updateAuthUI();
  }

  logoutBtn.addEventListener("click", async () => {
    try {
      await fetch("/api/auth/logout", { method: "POST" });
    } catch {
      // ignore
    }
    currentUser = null;
    updateAuthUI();
    showToast("Вы вышли из аккаунта");
  });

  applyTheme(document.documentElement.getAttribute("data-theme") || "dark");
  renderAll();
  refreshHealth();
  initAuth();
})();
