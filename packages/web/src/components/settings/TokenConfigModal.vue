<template>
  <Teleport to="body">
    <div class="modal-overlay" ref="overlayEl">
      <div class="modal-dialog token-config-modal">
        <div class="modal-header">
          <div class="modal-header-left">
            <span class="modal-header-icon">
              <KeyRound :size="18" />
            </span>
            <div class="modal-heading">
              <h2 class="modal-title">{{ t('tokenConfig.title') }}</h2>
              <p class="modal-subtitle">{{ t('tokenConfig.hint') }}</p>
            </div>
          </div>
          <button class="modal-close" @click="emit('close')" :title="t('common.close')">
            <X :size="16" />
          </button>
        </div>

        <div class="token-tabs">
          <button
            v-for="tab in tabs"
            :key="tab.id"
            class="token-tab"
            :class="{ active: activeTab === tab.id }"
            :data-tour-target="`token-tab-${tab.id}`"
            @click="activeTab = tab.id"
          ><component :is="tab.icon" :size="14" /> {{ tab.label }}</button>
        </div>

        <!-- LLM Models -->
        <div v-if="activeTab === 'llm'" class="token-section">
          <p class="token-section-hint">{{ t('tokenConfig.llmPrivateHint') }}</p>
          <!-- System default (read-only) -->
          <div v-if="systemDefault" class="token-service-row system-default-row">
            <div class="token-service-header">
              <Zap :size="16" class="token-service-icon" />
              <div class="token-service-info">
                <span class="token-service-label">{{ systemDefault.model_id }} Default</span>
                <span class="token-service-sub">{{ t('tokenConfig.systemDefault') }}</span>
              </div>
              <span class="token-hint-badge system-badge">{{ t('tokenConfig.system') }}</span>
            </div>
          </div>

          <!-- User model configs -->
          <div
            v-for="cfg in userConfigs"
            :key="cfg.config_id"
            :id="'cfg-' + cfg.config_id"
            class="token-service-row"
            :class="{
              'token-service-row--highlight': cfg.config_id === highlightedConfigId,
              'is-expanded': isExpanded(cfg.config_id),
            }"
          >
            <!-- Collapsed summary row: click (or the chevron) opens the edit form. -->
            <div class="token-service-header is-toggle" @click="toggleConfig(cfg.config_id)">
              <component :is="providerIcon(cfg.provider)" :size="16" class="token-service-icon" />
              <div class="token-service-info">
                <span class="token-service-label">{{ cfg.model_id }}</span>
                <span class="token-service-meta">
                  <span class="token-service-sub">{{ providerLabel(cfg.provider) }}</span>
                  <span v-if="cfg.key_hint" class="token-hint-badge">{{ cfg.key_hint }}</span>
                  <span v-if="cfg.complexity_tier" class="token-hint-badge tier-badge" :class="'tier-' + cfg.complexity_tier">{{ tierLabel(cfg.complexity_tier) }}</span>
                  <span v-if="cfg.context_window" class="token-hint-badge window-badge">{{ fmtWindow(cfg.context_window) }}</span>
                </span>
              </div>
              <span v-if="!isExpanded(cfg.config_id) && messages[cfg.config_id]" class="token-inline-msg" :class="messages[cfg.config_id].ok ? 'success' : 'error'">
                {{ messages[cfg.config_id].ok ? '✓' : '✗' }} {{ messages[cfg.config_id].text }}
              </span>
              <div class="token-header-actions">
                <button class="btn-sm secondary" @click.stop="testConfig(cfg.config_id)" :disabled="testing === cfg.config_id">
                  {{ testing === cfg.config_id ? t('common.testing') : t('common.test') }}
                </button>
                <button class="btn-sm danger" @click.stop="deleteConfig(cfg.config_id)" :disabled="saving === cfg.config_id">
                  {{ t('common.delete') }}
                </button>
                <button
                  class="token-expand-btn"
                  :aria-expanded="isExpanded(cfg.config_id)"
                  :title="isExpanded(cfg.config_id) ? t('common.cancel') : t('common.edit')"
                  @click.stop="toggleConfig(cfg.config_id)"
                >
                  <ChevronDown :size="16" :class="{ 'is-open': isExpanded(cfg.config_id) }" />
                </button>
              </div>
            </div>

            <div v-if="editForms[cfg.config_id] && isExpanded(cfg.config_id)" class="token-edit-block">
              <input
                v-model="editForms[cfg.config_id].model_id"
                class="input"
                :placeholder="t('tokenConfig.modelIdPlaceholder')"
              />
              <div class="token-url-row">
                <input
                  v-model="editForms[cfg.config_id].api_key"
                  class="input token-url-input"
                  type="password"
                  :placeholder="cfg.key_hint ? t('tokenConfig.keyConfiguredKeepEmpty') : t('tokenConfig.apiKey')"
                />
              </div>
              <div class="token-url-row">
                <input
                  v-model="editForms[cfg.config_id].base_url"
                  class="input token-url-input"
                  :placeholder="editForms[cfg.config_id].url_mode === 'full_url' ? t('tokenConfig.fullUrlPlaceholder') : t('tokenConfig.baseUrlOptional')"
                />
                <select v-model="editForms[cfg.config_id].url_mode" class="input token-url-mode-select">
                  <option value="base_url">{{ t('tokenConfig.baseUrl') }}</option>
                  <option value="full_url">{{ t('tokenConfig.fullUrl') }}</option>
                </select>
              </div>
              <div class="token-url-row">
                <select v-model="editForms[cfg.config_id].complexity_tier" class="input token-tier-select" @change="editForms[cfg.config_id].tierDirty = true">
                  <option :value="null">{{ t('tokenConfig.unspecified') }}</option>
                  <option value="low">{{ t('tokenConfig.tier.low') }}</option>
                  <option value="mid">{{ t('tokenConfig.tier.mid') }}</option>
                  <option value="high">{{ t('tokenConfig.tier.high') }}</option>
                </select>
                <span class="token-url-hint">{{ t('tokenConfig.tierHint') }}</span>
              </div>
              <div class="token-url-row">
                <input
                  v-model="editForms[cfg.config_id].context_window"
                  class="input token-url-input"
                  type="number"
                  min="1"
                  step="1000"
                  data-field="context_window"
                  :placeholder="t('tokenConfig.contextPlaceholder')"
                  @change="editForms[cfg.config_id].windowDirty = true"
                />
                <span class="token-url-hint">{{ t('tokenConfig.contextHintDefault', { window: fmtWindow(cfg.default_context_window) }) }}</span>
              </div>
              <!-- Thinking switch: only anthropic/gemini request thinking —
                   OpenAI CoT is parse-only, its control is reasoning_effort. -->
              <div v-if="cfg.provider === 'anthropic' || cfg.provider === 'google_gemini'" class="token-url-row">
                <select v-model="editForms[cfg.config_id].thinking_enabled" class="input token-tier-select">
                  <option :value="null">{{ t('tokenConfig.thinkingDefault') }}</option>
                  <option :value="true">{{ t('tokenConfig.thinkingOn') }}</option>
                  <option :value="false">{{ t('tokenConfig.thinkingOff') }}</option>
                </select>
                <span class="token-url-hint">{{ t('tokenConfig.thinkingHint') }}</span>
              </div>
              <div v-if="cfg.provider === 'openai' || cfg.provider === 'azure_openai'" class="token-url-row">
                <select v-model="editForms[cfg.config_id].reasoning_effort" class="input token-tier-select">
                  <option :value="null">{{ t('tokenConfig.effortNone') }}</option>
                  <!-- minimal 400s on o-series and from gpt-5.1 on — only the
                       gpt-5 / gpt-5-mini base ids accept it. -->
                  <option v-if="/^gpt-5(?:-|$)/.test(editForms[cfg.config_id].model_id || '')" value="minimal">{{ t('tokenConfig.effortMinimal') }}</option>
                  <option value="low">{{ t('tokenConfig.effortLow') }}</option>
                  <option value="medium">{{ t('tokenConfig.effortMedium') }}</option>
                  <option value="high">{{ t('tokenConfig.effortHigh') }}</option>
                  <!-- xhigh exists from gpt-5.2 / gpt-6 on; older ids 400 on it. -->
                  <option v-if="/gpt-5\.(?:[2-9]|\d{2,})|gpt-[6-9]/.test(editForms[cfg.config_id].model_id || '')" value="xhigh">{{ t('tokenConfig.effortXhigh') }}</option>
                </select>
                <span class="token-url-hint">{{ t('tokenConfig.effortHint') }}</span>
              </div>
              <div class="token-row-actions">
                <button class="btn-sm" @click="saveConfig(cfg.config_id)" :disabled="saving === cfg.config_id">
                  {{ saving === cfg.config_id ? t('common.saving') : t('common.save') }}
                </button>
                <button class="btn-sm secondary" @click="cancelEditConfig(cfg.config_id)">
                  {{ t('common.cancel') }}
                </button>
                <span v-if="messages[cfg.config_id]" class="token-inline-msg" :class="messages[cfg.config_id].ok ? 'success' : 'error'">
                  {{ messages[cfg.config_id].ok ? '✓' : '✗' }} {{ messages[cfg.config_id].text }}
                </span>
              </div>
            </div>
          </div>

          <!-- Empty state -->
          <div v-if="!userConfigs.length && !systemDefault" class="token-empty-state">
            {{ t('tokenConfig.emptyModels') }}
          </div>

          <!-- Add model button -->
          <div class="token-add-section">
            <div v-if="showAddForm" class="token-add-form">
              <select v-model="newProvider" class="input">
                <option value="" disabled>{{ t('tokenConfig.chooseProvider') }}</option>
                <option value="openai">OpenAI</option>
                <option value="anthropic">Anthropic</option>
                <option value="azure_openai">Azure OpenAI</option>
                <option value="google_gemini">Google Gemini</option>
              </select>
              <input v-model="newModelId" class="input" :placeholder="t('tokenConfig.modelIdHint')" />
              <input v-model="newApiKey" class="input" type="password" :placeholder="t('tokenConfig.apiKey')" />
              <div class="token-url-row">
                <input v-model="newBaseUrl" class="input token-url-input" :placeholder="newUrlMode === 'full_url' ? t('tokenConfig.fullUrlPlaceholder') : t('tokenConfig.baseUrlOptional')" />
                <select v-model="newUrlMode" class="input token-url-mode-select">
                  <option value="base_url">{{ t('tokenConfig.baseUrl') }}</option>
                  <option value="full_url">{{ t('tokenConfig.fullUrl') }}</option>
                </select>
              </div>
              <div class="token-url-row">
                <select v-model="newTier" class="input token-tier-select" @change="newTierDirty = true">
                  <option :value="null">{{ t('tokenConfig.unspecified') }}</option>
                  <option value="low">{{ t('tokenConfig.tier.low') }}</option>
                  <option value="mid">{{ t('tokenConfig.tier.mid') }}</option>
                  <option value="high">{{ t('tokenConfig.tier.high') }}</option>
                </select>
                <span class="token-url-hint">{{ t('tokenConfig.tierHintNew') }}</span>
              </div>
              <div class="token-url-row">
                <input
                  v-model="newContextWindow"
                  class="input token-url-input"
                  type="number"
                  min="1"
                  step="1000"
                  :placeholder="t('tokenConfig.contextPlaceholder')"
                  @change="newContextWindowDirty = true"
                />
                <span class="token-url-hint">{{ t('tokenConfig.contextHintNew') }}</span>
              </div>
              <div v-if="newProvider === 'anthropic' || newProvider === 'google_gemini'" class="token-url-row">
                <select v-model="newThinking" class="input token-tier-select">
                  <option :value="null">{{ t('tokenConfig.thinkingDefault') }}</option>
                  <option :value="true">{{ t('tokenConfig.thinkingOn') }}</option>
                  <option :value="false">{{ t('tokenConfig.thinkingOff') }}</option>
                </select>
                <span class="token-url-hint">{{ t('tokenConfig.thinkingHintNew') }}</span>
              </div>
              <div v-if="newProvider === 'openai' || newProvider === 'azure_openai'" class="token-url-row">
                <select v-model="newReasoningEffort" class="input token-tier-select">
                  <option :value="null">{{ t('tokenConfig.effortNone') }}</option>
                  <!-- minimal 400s from gpt-5.1 on — base gpt-5 / gpt-5-mini only. -->
                  <option v-if="/^gpt-5(?:-|$)/.test(newModelId)" value="minimal">{{ t('tokenConfig.effortMinimal') }}</option>
                  <option value="low">{{ t('tokenConfig.effortLow') }}</option>
                  <option value="medium">{{ t('tokenConfig.effortMedium') }}</option>
                  <option value="high">{{ t('tokenConfig.effortHigh') }}</option>
                  <!-- xhigh exists from gpt-5.2 / gpt-6 on; older ids 400 on it. -->
                  <option v-if="/gpt-5\.(?:[2-9]|\d{2,})|gpt-[6-9]/.test(newModelId)" value="xhigh">{{ t('tokenConfig.effortXhigh') }}</option>
                </select>
                <span class="token-url-hint">{{ t('tokenConfig.effortHintNew') }}</span>
              </div>
              <div class="token-row-actions">
                <button class="btn-sm" @click="addConfig" :disabled="!newProvider || !newModelId || saving === '__new__'">
                  {{ saving === '__new__' ? t('common.adding') : t('common.add') }}
                </button>
                <button class="btn-sm secondary" @click="testNewConfig" :disabled="!newProvider || !newModelId || !newApiKey || testing === '__new__'">
                  {{ testing === '__new__' ? t('common.testing') : t('common.test') }}
                </button>
                <button class="btn-sm secondary" @click="resetAddForm">{{ t('common.cancel') }}</button>
                <span v-if="messages['__new__']" class="token-inline-msg" :class="messages['__new__'].ok ? 'success' : 'error'">
                  {{ messages['__new__'].ok ? '✓' : '✗' }} {{ messages['__new__'].text }}
                </span>
              </div>
            </div>
            <button v-else class="btn-sm add-model-btn" @click="showAddForm = true">
              {{ t('tokenConfig.addModel') }}
            </button>
          </div>
        </div>

        <!-- Integrations -->
        <div v-else-if="activeTab === 'integrations'" class="token-section">
          <p class="token-section-hint">{{ t('tokenConfig.integrationsHint') }}</p>
          <!-- User-configured integration rows -->
          <div
            v-for="svc in configuredIntegrations"
            :key="svc.key"
            class="token-service-row"
          >
            <div class="token-service-header">
              <component :is="svc.icon" :size="16" class="token-service-icon" />
              <div class="token-service-info">
                <span class="token-service-label">{{ svc.label }}</span>
                <span class="token-service-meta">
                  <span class="token-service-sub">{{ svc.description }}</span>
                  <span v-if="savedKeys[svc.key] || projectSecretByKey[svc.key]?.key_hint" class="token-hint-badge">{{ savedKeys[svc.key] || projectSecretByKey[svc.key]?.key_hint }}</span>
                  <span v-if="integrationScopes[svc.key] === 'user' || integrationScopes[svc.key] === 'both'" class="scope-badge user-scope">{{ t('tokenConfig.userScopeBadge') }}</span>
                  <span v-if="integrationScopes[svc.key] === 'project' || integrationScopes[svc.key] === 'both'" class="scope-badge project-scope">{{ t('tokenConfig.projectScopeBadge') }}</span>
                </span>
              </div>
            </div>

            <div class="token-edit-block">
              <input
                v-if="integrationScopes[svc.key] !== 'project'"
                v-model="formValues[svc.key + ':base_url']"
                class="input"
                type="text"
                :placeholder="integrationDefaults[svc.key] ? t('tokenConfig.systemDefaultBase', { url: integrationDefaults[svc.key] }) : t('tokenConfig.baseUrl')"
              />
              <input
                v-model="formValues[svc.key]"
                class="input"
                :type="svc.sensitive === false ? 'text' : 'password'"
                :placeholder="savedKeys[svc.key] || projectSecretByKey[svc.key] ? t('tokenConfig.keyConfiguredKeepEmpty') : svc.placeholder"
              />
              <template v-if="svc.extraFields">
                <div v-for="field in svc.extraFields" :key="field.key" class="token-url-row">
                <input
                  v-model="formValues[field.key]"
                  class="input token-url-input"
                  :type="field.sensitive === false ? 'text' : 'password'"
                  :placeholder="savedKeys[field.key] || projectSecretByKey[field.key] ? t('tokenConfig.keyConfigured') : field.placeholder"
                />
                  <span class="token-url-hint">{{ field.label }}</span>
                </div>
              </template>
              <div class="token-row-actions">
                <button class="btn-sm" @click="saveIntegration(svc)" :disabled="saving === svc.key">
                  {{ saving === svc.key ? t('common.saving') : t('common.save') }}
                </button>
                <button class="btn-sm secondary" @click="testService(svc.key)" :disabled="testing === svc.key">
                  {{ testing === svc.key ? t('common.testing') : t('common.test') }}
                </button>
                <button class="btn-sm danger" @click="deleteIntegration(svc.key)" :disabled="saving === svc.key">
                  {{ t('common.delete') }}
                </button>
                <span v-if="messages[svc.key]" class="token-inline-msg" :class="messages[svc.key].ok ? 'success' : 'error'">
                  {{ messages[svc.key].ok ? '✓' : '✗' }} {{ messages[svc.key].text }}
                </span>
              </div>
            </div>
          </div>

          <!-- Empty state -->
          <div v-if="!configuredIntegrations.length" class="token-empty-state">
            {{ t('tokenConfig.emptyIntegrations') }}
          </div>

          <!-- Add integration section -->
          <div class="token-add-section">
            <div v-if="showAddIntegrationForm" class="token-add-form token-add-form--integrations">
              <!-- Connector picker: one tile per not-yet-configured service. -->
              <div class="integration-picker" role="radiogroup">
                <button
                  v-for="svc in availableToAdd"
                  :key="svc.key"
                  type="button"
                  class="integration-option"
                  :class="{ selected: newIntegrationKey === svc.key }"
                  role="radio"
                  :aria-checked="newIntegrationKey === svc.key"
                  @click="newIntegrationKey = svc.key"
                >
                  <span class="integration-option-icon"><component :is="svc.icon" :size="18" /></span>
                  <span class="integration-option-text">
                    <span class="integration-option-name">{{ svc.label }}</span>
                    <span class="integration-option-desc">{{ svc.description }}</span>
                  </span>
                </button>
              </div>
              <input
                v-if="newIntegrationKey"
                v-model="formValues[newIntegrationKey + ':base_url']"
                class="input"
                type="text"
                :placeholder="integrationDefaults[newIntegrationKey] ? t('tokenConfig.systemDefaultBase', { url: integrationDefaults[newIntegrationKey] }) : t('tokenConfig.baseUrl')"
              />
              <input
                v-if="newIntegrationKey"
                v-model="formValues[newIntegrationKey]"
                class="input"
                type="password"
                :placeholder="newIntegrationService?.placeholder || t('tokenConfig.apiToken')"
              />
              <template v-if="newIntegrationKey && newIntegrationService?.extraFields">
                <div v-for="field in newIntegrationService.extraFields" :key="field.key" class="token-url-row">
                  <input
                    v-model="formValues[field.key]"
                    class="input token-url-input"
                    :type="field.sensitive === false ? 'text' : 'password'"
                    :placeholder="field.placeholder"
                  />
                  <span class="token-url-hint">{{ field.label }}</span>
                </div>
              </template>
              <div class="token-row-actions">
                <button class="btn-sm" @click="addIntegration" :disabled="!newIntegrationKey || !formValues[newIntegrationKey] || saving === '__new_integration__'">
                  {{ saving === '__new_integration__' ? t('common.adding') : t('common.add') }}
                </button>
                <button class="btn-sm secondary" @click="testNewIntegration" :disabled="!newIntegrationKey || !formValues[newIntegrationKey] || testing === '__new_integration__'">
                  {{ testing === '__new_integration__' ? t('common.testing') : t('common.test') }}
                </button>
                <button class="btn-sm secondary" @click="cancelAddIntegration">{{ t('common.cancel') }}</button>
                <span v-if="messages['__new_integration__']" class="token-inline-msg" :class="messages['__new_integration__'].ok ? 'success' : 'error'">
                  {{ messages['__new_integration__'].ok ? '✓' : '✗' }} {{ messages['__new_integration__'].text }}
                </span>
              </div>
            </div>
            <button v-else-if="availableToAdd.length" class="btn-sm add-model-btn" @click="showAddIntegrationForm = true">
              {{ t('tokenConfig.addIntegration') }}
            </button>
          </div>

          <!-- MCP servers -->
          <div class="token-section mcp-section">
            <div class="token-section-title">
              <Zap :size="14" class="token-section-icon" />
              <span>{{ t('tokenConfig.mcpTitle') }}</span>
            </div>
            <p class="token-section-hint" v-html="t('tokenConfig.mcpHint')"></p>

            <!-- Global server add/edit form -->
            <div v-if="showMcpForm" class="token-edit-block mcp-edit-block">
              <div class="mcp-form-grid">
                <input v-model="mcpForm.name" class="input" type="text" :placeholder="t('tokenConfig.mcpNamePlaceholder')" />
                <input v-model="mcpForm.url" class="input" type="text" :placeholder="t('tokenConfig.mcpUrlPlaceholder')" />
                <select v-model="mcpForm.transport" class="input">
                  <option value="auto">{{ t('tokenConfig.mcpTransportAuto') }}</option>
                  <option value="streamable_http">streamable_http</option>
                  <option value="sse">sse</option>
                </select>
                <select v-model="mcpForm.auth_type" class="input">
                  <option value="none">{{ t('tokenConfig.authNone') }}</option>
                  <option value="bearer">{{ t('tokenConfig.authBearer') }}</option>
                  <option value="header">{{ t('tokenConfig.authHeader') }}</option>
                </select>
                <input
                  v-if="mcpForm.auth_type === 'header'"
                  v-model="mcpForm.auth_header_name"
                  class="input"
                  type="text"
                  :placeholder="t('tokenConfig.headerNamePlaceholder')"
                />
                <label class="mcp-toggle">
                  <input v-model="mcpForm.enabled" type="checkbox" />
                  {{ t('tokenConfig.enabled') }}
                </label>
              </div>
              <!-- slug / secret key are derived from the name — no inputs, shown as a preview -->
              <p v-if="mcpDerivedSlug" class="mcp-derived-hint">
                <span>{{ t('tokenConfig.mcpDerivedSlug', { slug: mcpDerivedSlug }) }}</span>
                <span v-if="mcpForm.auth_type !== 'none'">{{ t('tokenConfig.secretKeyTitle', { key: mcpDerivedSecretRef }) }}</span>
              </p>
              <div class="token-row-actions">
                <button class="btn-sm" @click="saveMcpServer" :disabled="mcpSaving || (!mcpEditId && !mcpForm.name.trim())">
                  {{ mcpSaving ? t('common.saving') : t('common.save') }}
                </button>
                <button class="btn-sm secondary" @click="cancelMcpForm">{{ t('common.cancel') }}</button>
              </div>
            </div>
            <button v-else class="btn-sm add-model-btn" @click="openMcpForm()">
              {{ t('tokenConfig.addGlobalServer') }}
            </button>

            <div v-if="mcpLoading" class="token-empty-state">{{ t('common.loading') }}</div>
            <div v-else-if="!mcpServers.length" class="token-empty-state">{{ t('tokenConfig.emptyMcp') }}</div>
            <ul v-else class="mcp-list">
              <li v-for="s in mcpServers" :key="s.server_id || s.slug" class="mcp-item">
                <div class="mcp-item-main">
                  <span class="mcp-name">{{ s.name }}</span>
                  <span class="mcp-slug">{{ s.slug }}</span>
                  <span class="scope-badge" :class="s.scope === 'global' ? 'user-scope' : 'project-scope'">
                    {{ s.scope === 'global' ? t('tokenConfig.scopeGlobal') : t('tokenConfig.scopeProject') }}
                  </span>
                </div>
                <div class="mcp-item-meta">
                  <span v-if="s.url" class="mcp-url" :title="s.url">{{ s.url }}</span>
                  <span class="mcp-status" :class="s.enabled ? 'on' : 'off'">{{ s.enabled ? t('tokenConfig.enabledStatus') : t('tokenConfig.disabledStatus') }}</span>
                  <span
                    v-if="s.auth_type && s.auth_type !== 'none'"
                    class="mcp-auth"
                    :class="s.has_secret ? 'ok' : 'warn'"
                    :title="s.secret_ref ? t('tokenConfig.secretKeyTitle', { key: s.secret_ref }) : ''"
                  >
                    {{ s.has_secret ? t('tokenConfig.secretConfigured') : t('tokenConfig.secretMissing') }}
                  </span>
                  <button
                    v-if="s.auth_type && s.auth_type !== 'none' && s.secret_ref"
                    class="btn-sm secondary"
                    @click="toggleSecretConfig(s)"
                  >
                    {{ t('tokenConfig.configureSecret') }}
                  </button>
                  <template v-if="secretConfigFor === s.server_id">
                    <input
                      v-model="secretConfigValue"
                      class="input mcp-secret-input"
                      type="password"
                      :placeholder="t('tokenConfig.secretValuePlaceholder')"
                      @keyup.enter="saveSecretValue(s)"
                    />
                    <button class="btn-sm" :disabled="secretSaving || !secretConfigValue" @click="saveSecretValue(s)">
                      {{ secretSaving ? t('common.saving') : t('common.save') }}
                    </button>
                    <button class="btn-sm secondary" @click="secretConfigFor = null; secretConfigValue = ''">
                      {{ t('common.cancel') }}
                    </button>
                  </template>
                  <template v-if="s.scope === 'global'">
                    <button class="btn-sm" @click="openMcpForm(s)">{{ t('tokenConfig.edit') }}</button>
                    <button class="btn-sm secondary" @click="testMcpServer(s)" :disabled="mcpTesting === s.server_id">
                      {{ mcpTesting === s.server_id ? t('common.testing') : t('common.test') }}
                    </button>
                    <button class="btn-sm secondary" @click="deleteMcpServer(s)">{{ t('common.delete') }}</button>
                  </template>
                </div>
              </li>
            </ul>
            <span v-if="mcpMessage.text" class="token-inline-msg mcp-inline-msg" :class="mcpMessage.ok ? 'success' : 'error'">
              {{ mcpMessage.ok ? '✓' : '✗' }} {{ mcpMessage.text }}
            </span>
          </div>

          <!-- Email servers (IMAP/SMTP) — repeatable, one row per mailbox -->
          <div class="token-section mcp-section">
            <div class="token-section-title">
              <Mail :size="14" class="token-section-icon" />
              <span>{{ t('tokenConfig.emailTitle') }}</span>
            </div>
            <p class="token-section-hint">{{ t('tokenConfig.emailHint') }}</p>

            <!-- Server add/edit form -->
            <div v-if="showEmailForm" class="token-edit-block mcp-edit-block">
              <div class="mcp-form-grid">
                <input v-model="emailForm.display_name" class="input" type="text" :placeholder="t('tokenConfig.emailNamePlaceholder')" />
                <input v-model="emailForm.slug" class="input" type="text" :placeholder="t('tokenConfig.emailSlugPlaceholder')" />
                <input v-model="emailForm.imap_host" class="input" type="text" :placeholder="t('tokenConfig.emailImapHostPlaceholder')" />
                <input v-model.number="emailForm.imap_port" class="input" type="number" min="1" max="65535" :placeholder="t('tokenConfig.emailPortPlaceholder', { port: 993 })" />
                <select v-model="emailForm.imap_security" class="input">
                  <option value="ssl">IMAP SSL</option>
                  <option value="starttls">IMAP STARTTLS</option>
                  <option value="none">IMAP {{ t('tokenConfig.emailSecurityNone') }}</option>
                </select>
                <input v-model="emailForm.smtp_host" class="input" type="text" :placeholder="t('tokenConfig.emailSmtpHostPlaceholder')" />
                <input v-model.number="emailForm.smtp_port" class="input" type="number" min="1" max="65535" :placeholder="t('tokenConfig.emailPortPlaceholder', { port: 587 })" />
                <select v-model="emailForm.smtp_security" class="input">
                  <option value="ssl">SMTP SSL</option>
                  <option value="starttls">SMTP STARTTLS</option>
                  <option value="none">SMTP {{ t('tokenConfig.emailSecurityNone') }}</option>
                </select>
                <input v-model="emailForm.username" class="input" type="text" :placeholder="t('tokenConfig.emailUsernamePlaceholder')" />
                <input
                  v-model="emailForm.password"
                  class="input"
                  type="password"
                  :placeholder="emailEditId ? t('tokenConfig.keyConfiguredKeepEmpty') : t('tokenConfig.emailPasswordPlaceholder')"
                />
                <label class="mcp-toggle">
                  <input v-model="emailForm.allow_private_network" type="checkbox" />
                  {{ t('tokenConfig.emailAllowPrivate') }}
                </label>
                <label class="mcp-toggle">
                  <input v-model="emailForm.enabled" type="checkbox" />
                  {{ t('tokenConfig.enabled') }}
                </label>
              </div>
              <div class="token-row-actions">
                <button class="btn-sm" @click="saveEmailServer" :disabled="emailSaving || !emailFormReady">
                  {{ emailSaving ? t('common.saving') : t('common.save') }}
                </button>
                <button class="btn-sm secondary" @click="cancelEmailForm">{{ t('common.cancel') }}</button>
              </div>
            </div>
            <button v-else class="btn-sm add-model-btn" @click="openEmailForm()">
              {{ t('tokenConfig.emailAddServer') }}
            </button>

            <div v-if="emailLoading" class="token-empty-state">{{ t('common.loading') }}</div>
            <div v-else-if="!emailServers.length" class="token-empty-state">{{ t('tokenConfig.emailEmpty') }}</div>
            <ul v-else class="mcp-list">
              <li v-for="s in emailServers" :key="s.email_server_id" class="mcp-item">
                <div class="mcp-item-main">
                  <span class="mcp-name">{{ s.display_name || s.slug }}</span>
                  <span class="mcp-slug">{{ s.slug }}</span>
                  <span v-if="s.key_hint" class="token-hint-badge">{{ s.key_hint }}</span>
                </div>
                <div class="mcp-item-meta">
                  <span class="mcp-url">IMAP {{ s.imap_host }}:{{ s.imap_port }} · SMTP {{ s.smtp_host }}:{{ s.smtp_port }}</span>
                  <span class="mcp-slug">{{ s.username }}</span>
                  <span class="mcp-status" :class="s.enabled ? 'on' : 'off'">{{ s.enabled ? t('tokenConfig.enabledStatus') : t('tokenConfig.disabledStatus') }}</span>
                  <button class="btn-sm" @click="openEmailForm(s)">{{ t('tokenConfig.edit') }}</button>
                  <button class="btn-sm secondary" @click="testEmailServer(s)" :disabled="emailTesting === s.email_server_id">
                    {{ emailTesting === s.email_server_id ? t('common.testing') : t('common.test') }}
                  </button>
                  <button class="btn-sm secondary" @click="deleteEmailServer(s)">{{ t('common.delete') }}</button>
                </div>
              </li>
            </ul>
            <span v-if="emailMessage.text" class="token-inline-msg mcp-inline-msg" :class="emailMessage.ok ? 'success' : 'error'">
              {{ emailMessage.ok ? '✓' : '✗' }} {{ emailMessage.text }}
            </span>
          </div>

          <!-- QQ / 企业微信 渠道应用 + 群绑定 -->
          <div class="token-section mcp-section">
            <div class="token-section-title">
              <MessageSquare :size="14" class="token-section-icon" />
              <span>{{ t('tokenConfig.channelTitle') }}</span>
            </div>
            <p class="token-section-hint">{{ t('tokenConfig.channelHint') }}</p>

            <!-- Channel app add/edit form -->
            <div v-if="showChannelForm" class="token-edit-block mcp-edit-block">
              <div class="mcp-form-grid">
                <select v-model="channelForm.platform" class="input">
                  <option value="qq">QQ</option>
                  <option value="wecom">WeCom 企业微信</option>
                </select>
                <input v-model="channelForm.display_name" class="input" type="text" :placeholder="t('tokenConfig.channelNamePlaceholder')" />
                <input v-model="channelForm.slug" class="input" type="text" :placeholder="t('tokenConfig.channelSlugPlaceholder')" />
                <input v-model="channelForm.app_id" class="input" type="text" :placeholder="channelForm.platform === 'qq' ? t('tokenConfig.channelQqAppIdPlaceholder') : t('tokenConfig.channelWecomCorpidPlaceholder')" />
                <input
                  v-if="channelForm.platform === 'wecom'"
                  v-model="channelForm.external_agent_id"
                  class="input"
                  type="text"
                  :placeholder="t('tokenConfig.channelAgentIdPlaceholder')"
                />
                <template v-if="channelForm.platform === 'qq'">
                  <input
                    v-model="channelForm.secret"
                    class="input"
                    type="password"
                    :placeholder="channelEditId ? t('tokenConfig.keyConfiguredKeepEmpty') : t('tokenConfig.channelQqSecretPlaceholder')"
                  />
                  <input
                    v-model="channelForm.token"
                    class="input"
                    type="password"
                    :placeholder="channelEditId ? t('tokenConfig.keyConfiguredKeepEmpty') : t('tokenConfig.channelQqTokenPlaceholder')"
                  />
                  <input
                    v-model="channelForm.public_key"
                    class="input"
                    type="password"
                    :placeholder="channelEditId ? t('tokenConfig.keyConfiguredKeepEmpty') : t('tokenConfig.channelQqPubkeyPlaceholder')"
                  />
                </template>
                <template v-else>
                  <input
                    v-model="channelForm.corpsecret"
                    class="input"
                    type="password"
                    :placeholder="channelEditId ? t('tokenConfig.keyConfiguredKeepEmpty') : t('tokenConfig.channelCorpsecretPlaceholder')"
                  />
                  <input
                    v-model="channelForm.receive_token"
                    class="input"
                    type="password"
                    :placeholder="channelEditId ? t('tokenConfig.keyConfiguredKeepEmpty') : t('tokenConfig.channelReceiveTokenPlaceholder')"
                  />
                  <input
                    v-model="channelForm.encoding_aes_key"
                    class="input"
                    type="password"
                    :placeholder="channelEditId ? t('tokenConfig.keyConfiguredKeepEmpty') : t('tokenConfig.channelAesKeyPlaceholder')"
                  />
                </template>
                <label class="mcp-toggle">
                  <input v-model="channelForm.enabled" type="checkbox" />
                  {{ t('tokenConfig.enabled') }}
                </label>
              </div>
              <div class="token-row-actions">
                <button class="btn-sm" @click="saveChannelApp" :disabled="channelSaving || !channelFormReady">
                  {{ channelSaving ? t('common.saving') : t('common.save') }}
                </button>
                <button class="btn-sm secondary" @click="cancelChannelForm">{{ t('common.cancel') }}</button>
              </div>
            </div>
            <button v-else class="btn-sm add-model-btn" @click="openChannelForm()">
              {{ t('tokenConfig.channelAddApp') }}
            </button>

            <div v-if="channelLoading" class="token-empty-state">{{ t('common.loading') }}</div>
            <div v-else-if="!channelApps.length" class="token-empty-state">{{ t('tokenConfig.channelEmpty') }}</div>
            <ul v-else class="mcp-list">
              <li v-for="s in channelApps" :key="s.channel_app_id" class="mcp-item">
                <div class="mcp-item-main">
                  <span class="mcp-name">{{ s.display_name || s.slug }}</span>
                  <span class="mcp-slug">{{ s.platform === 'qq' ? 'QQ' : 'WeCom' }} · {{ s.slug }}</span>
                  <span v-if="s.key_hint" class="token-hint-badge">{{ s.key_hint }}</span>
                </div>
                <div class="mcp-item-meta">
                  <span class="mcp-url mcp-slug" :title="s.hook_url">{{ s.app_id }}</span>
                  <span class="mcp-status" :class="s.enabled ? 'on' : 'off'">{{ s.enabled ? t('tokenConfig.enabledStatus') : t('tokenConfig.disabledStatus') }}</span>
                  <button class="btn-sm secondary" @click="copyHookUrl(s)" :title="t('tokenConfig.channelCopyHook')">
                    {{ t('tokenConfig.channelCopyHook') }}
                  </button>
                  <button class="btn-sm" @click="openChannelForm(s)">{{ t('tokenConfig.edit') }}</button>
                  <button class="btn-sm secondary" @click="testChannelApp(s)" :disabled="channelTesting === s.channel_app_id">
                    {{ channelTesting === s.channel_app_id ? t('common.testing') : t('common.test') }}
                  </button>
                  <button class="btn-sm secondary" @click="deleteChannelApp(s)">{{ t('common.delete') }}</button>
                </div>
              </li>
            </ul>
            <span v-if="channelMessage.text" class="token-inline-msg mcp-inline-msg" :class="channelMessage.ok ? 'success' : 'error'">
              {{ channelMessage.ok ? '✓' : '✗' }} {{ channelMessage.text }}
            </span>

            <!-- 群绑定 -->
            <div class="token-section-title" style="margin-top: 14px">
              <Users :size="14" class="token-section-icon" />
              <span>{{ t('tokenConfig.channelBindingsTitle') }}</span>
            </div>
            <p class="token-section-hint">{{ t('tokenConfig.channelBindingsHint') }}</p>

            <div v-if="showBindingForm" class="token-edit-block mcp-edit-block">
              <div class="mcp-form-grid">
                <select v-model="bindingForm.channel_app_id" class="input">
                  <option value="" disabled>{{ t('tokenConfig.channelAppPlaceholder') }}</option>
                  <option v-for="a in channelApps" :key="a.channel_app_id" :value="a.channel_app_id">
                    {{ a.display_name || a.slug }}
                  </option>
                </select>
                <select v-model="bindingForm.project_id" class="input">
                  <option value="" disabled>{{ t('tokenConfig.channelProjectPlaceholder') }}</option>
                  <option v-for="p in projectStore.projects" :key="p.project_id" :value="p.project_id">
                    {{ p.display_name || p.slug }}
                  </option>
                </select>
                <input v-model="bindingForm.external_group_id" class="input" type="text" :placeholder="t('tokenConfig.channelGroupIdPlaceholder')" />
                <input v-model="bindingForm.display_name" class="input" type="text" :placeholder="t('tokenConfig.channelGroupNamePlaceholder')" />
                <input v-model="bindingForm.agent_slug" class="input" type="text" :placeholder="t('tokenConfig.channelAgentSlugPlaceholder')" />
                <label class="mcp-toggle">
                  <input v-model="bindingForm.inbound_enabled" type="checkbox" />
                  {{ t('tokenConfig.channelInbound') }}
                </label>
                <label class="mcp-toggle">
                  <input v-model="bindingForm.trigger_on_mention" type="checkbox" />
                  {{ t('tokenConfig.channelTrigger') }}
                </label>
                <label class="mcp-toggle">
                  <input v-model="bindingForm.enabled" type="checkbox" />
                  {{ t('tokenConfig.enabled') }}
                </label>
              </div>
              <div class="token-row-actions">
                <button class="btn-sm" @click="saveBinding" :disabled="bindingSaving || !bindingFormReady">
                  {{ bindingSaving ? t('common.saving') : t('common.save') }}
                </button>
                <button class="btn-sm secondary" @click="cancelBindingForm">{{ t('common.cancel') }}</button>
              </div>
            </div>
            <button v-else class="btn-sm add-model-btn" @click="openBindingForm()">
              {{ t('tokenConfig.channelAddBinding') }}
            </button>

            <div v-if="bindingLoading" class="token-empty-state">{{ t('common.loading') }}</div>
            <div v-else-if="!channelBindings.length" class="token-empty-state">{{ t('tokenConfig.channelBindingsEmpty') }}</div>
            <ul v-else class="mcp-list">
              <li v-for="b in channelBindings" :key="b.channel_binding_id" class="mcp-item">
                <div class="mcp-item-main">
                  <span class="mcp-name">{{ b.display_name || b.external_group_id }}</span>
                  <span class="mcp-slug">{{ b.external_group_id }}</span>
                </div>
                <div class="mcp-item-meta">
                  <span class="mcp-slug">{{ b.agent_slug || t('tokenConfig.channelDefaultAgent') }}</span>
                  <span class="mcp-status" :class="b.enabled ? 'on' : 'off'">{{ b.enabled ? t('tokenConfig.enabledStatus') : t('tokenConfig.disabledStatus') }}</span>
                  <button class="btn-sm" @click="openBindingForm(b)">{{ t('tokenConfig.edit') }}</button>
                  <button class="btn-sm secondary" @click="deleteBinding(b)">{{ t('common.delete') }}</button>
                </div>
              </li>
            </ul>
            <span v-if="bindingMessage.text" class="token-inline-msg mcp-inline-msg" :class="bindingMessage.ok ? 'success' : 'error'">
              {{ bindingMessage.ok ? '✓' : '✗' }} {{ bindingMessage.text }}
            </span>
          </div>
        </div>
      </div>
    </div>
  </Teleport>
</template>

<script setup lang="ts">
import { ref, reactive, computed, onMounted, onUnmounted, watch, nextTick } from 'vue'
import { useI18n } from 'vue-i18n'
import { KeyRound, X, Cpu, Zap, Cloud, GitBranch, BookOpen, Globe, Sparkles, Mail, MessageSquare, Users, ChevronDown } from 'lucide-vue-next'
import { apiFetch, ApiError } from '@/api/client'
import { modelConfigsApi } from '@/api/modelConfigs'
import { createProjectSecret, deleteProjectSecret, listProjectSecrets, updateProjectSecret } from '@/api/projectSecrets'
import { useAgentStore } from '@/stores/agent'
import { useProjectStore } from '@/stores/project'
import { inferTier } from '@/utils/modelTier'
import { inferContextWindow } from '@/utils/contextWindow'
import { useClickOutside } from '@/composables/useClickOutside'
import type { ProjectSecret, ReasoningEffort } from '@/types'

const emit = defineEmits<{ close: [] }>()
// ?config=<id> from the context_exceeded bubble: scroll to & focus that row's
// context-size input once the forms are built.
const props = defineProps<{ targetConfigId?: string | null }>()
const overlayEl = ref<HTMLElement | null>(null)
useClickOutside(overlayEl, () => emit('close'), true)
const { t } = useI18n()
const agentStore = useAgentStore()
const projectStore = useProjectStore()

const activeTab = ref<'llm' | 'integrations'>('llm')
const tabs = [
  { id: 'llm' as const, label: t('tokenConfig.tabLlm'), icon: Cpu },
  { id: 'integrations' as const, label: t('tokenConfig.tabIntegrations'), icon: Globe },
]

// ── LLM Model Configs ──────────────────────────────────────────────

const systemDefault = computed(() => agentStore.modelConfigs.find(c => c.is_system) ?? null)
const userConfigs = computed(() => agentStore.modelConfigs.filter(c => !c.is_system))

const editForms = reactive<Record<string, { model_id: string; api_key: string; base_url: string; url_mode: string; complexity_tier: 'low' | 'mid' | 'high' | null; context_window: string; thinking_enabled: boolean | null; reasoning_effort: ReasoningEffort | null; tierDirty: boolean; windowDirty: boolean }>>({})

// The model id each form's tier/window were last inferred for. Guards the
// re-inference watcher below against firing on unrelated store refreshes
// (a getter returning a fresh array makes the watcher run whenever any
// dependency changes, not just model id changes — without this guard it
// would clobber loaded values with inferred defaults on every reopen).
const inferredFor = reactive<Record<string, string>>({})

function initEditForms() {
  for (const cfg of userConfigs.value) {
    if (!editForms[cfg.config_id]) {
      editForms[cfg.config_id] = {
        model_id: cfg.model_id,
        api_key: '',
        base_url: cfg.base_url ?? '',
        url_mode: cfg.url_mode ?? 'base_url',
        // Stored value wins; otherwise show the name-matched pair so the
        // fields always display the matched value or the user's choice —
        // never an empty field for a model that has one.
        complexity_tier: cfg.complexity_tier ?? inferTier(cfg.provider, cfg.model_id),
        context_window: cfg.context_window ? String(cfg.context_window) : String(inferContextWindow(cfg.provider, cfg.model_id)),
        thinking_enabled: cfg.thinking_enabled,
        reasoning_effort: cfg.reasoning_effort,
        tierDirty: false,
        windowDirty: false,
      }
      inferredFor[cfg.config_id] = cfg.model_id
    }
  }
}

watch(userConfigs, initEditForms, { immediate: true })

// ── Row expansion ───────────────────────────────────────────────────
// Model rows render as a summary (name / provider / badges) and open their
// edit form on demand — with every form permanently open, four models were a
// wall of thirty unlabeled inputs.
const expandedConfigs = reactive(new Set<string>())

function isExpanded(configId: string): boolean {
  return expandedConfigs.has(configId)
}

function toggleConfig(configId: string): void {
  if (expandedConfigs.has(configId)) expandedConfigs.delete(configId)
  else expandedConfigs.add(configId)
}

/** Discard unsaved edits and close the row (the Cancel action). */
function cancelEditConfig(configId: string): void {
  delete editForms[configId]
  delete inferredFor[configId]
  delete messages[configId]
  initEditForms()
  expandedConfigs.delete(configId)
}

// ── Context-overflow targeting (context_exceeded bubble → ?config=<id>) ──

const highlightedConfigId = ref<string | null>(null)
let highlightTimer: ReturnType<typeof setTimeout> | null = null

function scrollToContextField(configId: string | null) {
  if (!configId) return
  // The targeted row's form must be open before its input can be focused.
  expandedConfigs.add(configId)
  // The row only exists once its edit block is rendered — initEditForms runs
  // synchronously in the userConfigs watcher, so wait a tick for the DOM.
  void nextTick(() => {
    const row = document.getElementById(`cfg-${configId}`)
    if (!row) return  // unknown id → plain open (graceful)
    row.scrollIntoView({ block: 'center', behavior: 'smooth' })
    const input = row.querySelector<HTMLInputElement>('input[data-field="context_window"]')
    input?.focus({ preventScroll: true })
    highlightedConfigId.value = configId
    if (highlightTimer) clearTimeout(highlightTimer)
    highlightTimer = setTimeout(() => { highlightedConfigId.value = null }, 2400)
  })
}

let targetLanded = false
watch(
  [() => props.targetConfigId, userConfigs],
  ([id]) => {
    if (!id || targetLanded) return
    scrollToContextField(id)
    // Cold visit: configs load async — the first attempt may run before the
    // row exists. The DOM check in nextTick flips this once it lands.
    void nextTick(() => { targetLanded = document.getElementById(`cfg-${id}`) != null })
  },
  { immediate: true },
)
onUnmounted(() => { if (highlightTimer) clearTimeout(highlightTimer) })

// Same rule as the add form: re-infer tier/window when the model id changes
// unless the user explicitly overrode that field, so a save persists the
// matched pair for the current model id instead of the previous one's.
// The getter returns a fresh array so this fires on any store refresh —
// the inferredFor guard makes it a no-op unless a model id actually changed.
watch(
  () => userConfigs.value.map((c) => `${c.config_id}:${c.provider}:${editForms[c.config_id]?.model_id ?? ''}`),
  () => {
    for (const cfg of userConfigs.value) {
      const form = editForms[cfg.config_id]
      if (!form) continue
      if (inferredFor[cfg.config_id] === form.model_id) continue
      inferredFor[cfg.config_id] = form.model_id
      if (!form.tierDirty) form.complexity_tier = inferTier(cfg.provider, form.model_id)
      if (!form.windowDirty) form.context_window = String(inferContextWindow(cfg.provider, form.model_id))
    }
  }
)

function providerIcon(provider: string) {
  switch (provider) {
    case 'anthropic': return Cpu
    case 'openai': return Zap
    case 'azure_openai': return Cloud
    case 'google_gemini': return Sparkles
    default: return Zap
  }
}

function providerLabel(provider: string) {
  switch (provider) {
    case 'anthropic': return 'Anthropic (Claude)'
    case 'openai': return 'OpenAI'
    case 'azure_openai': return 'Azure OpenAI'
    case 'google_gemini': return 'Google Gemini'
    default: return provider
  }
}

function tierLabel(tier: 'low' | 'mid' | 'high'): string {
  switch (tier) {
    case 'low': return t('tokenConfig.tierBadge.low')
    case 'mid': return t('tokenConfig.tierBadge.mid')
    case 'high': return t('tokenConfig.tierBadge.high')
  }
}

/** Compact window display: 128000 → "128k", 1048576 → "1049k". */
function fmtWindow(n: number | null | undefined): string {
  return n ? `${Math.round(n / 1000)}k` : ''
}

const saving = ref<string | null>(null)
const testing = ref<string | null>(null)
const messages = reactive<Record<string, { ok: boolean; text: string }>>({})

async function saveConfig(configId: string) {
  saving.value = configId
  delete messages[configId]
  try {
    const form = editForms[configId]
    const body: {
      model_id?: string; api_key?: string; base_url?: string; url_mode?: string
      complexity_tier?: 'low' | 'mid' | 'high' | null
      context_window?: number | null
      thinking_enabled?: boolean | null
      reasoning_effort?: ReasoningEffort | null
    } = {}
    if (form.model_id) body.model_id = form.model_id
    if (form.api_key) body.api_key = form.api_key
    if (form.base_url !== undefined) body.base_url = form.base_url
    if (form.url_mode) body.url_mode = form.url_mode
    body.complexity_tier = form.complexity_tier
    const windowNum = Number(form.context_window)
    body.context_window = form.context_window && Number.isFinite(windowNum) ? windowNum : null
    // Always send: the API treats an explicit null as "clear override".
    body.thinking_enabled = form.thinking_enabled
    body.reasoning_effort = form.reasoning_effort
    await agentStore.updateModelConfig(configId, body)
    form.api_key = ''
    messages[configId] = { ok: true, text: t('common.saved') }
    // Back to the summary row; the header keeps showing the result.
    expandedConfigs.delete(configId)
  } catch (e) {
    messages[configId] = { ok: false, text: e instanceof Error ? e.message : t('common.saveFailed') }
  } finally {
    saving.value = null
  }
}

async function testConfig(configId: string) {
  testing.value = configId
  delete messages[configId]
  try {
    const res = await modelConfigsApi.test(configId)
    messages[configId] = res.ok
      ? { ok: true, text: t('common.connectionOk') }
      : { ok: false, text: res.error || t('common.connectionFailed') }
  } catch (e) {
    messages[configId] = { ok: false, text: e instanceof Error ? e.message : t('common.testFailed') }
  } finally {
    testing.value = null
  }
}

async function deleteConfig(configId: string) {
  saving.value = configId
  delete messages[configId]
  try {
    await agentStore.removeModelConfig(configId)
    delete editForms[configId]
    delete inferredFor[configId]
  } catch (e) {
    messages[configId] = { ok: false, text: e instanceof Error ? e.message : t('common.deleteFailed') }
  } finally {
    saving.value = null
  }
}

// ── Add New Model ──────────────────────────────────────────────────

const showAddForm = ref(false)
const newProvider = ref('')
const newModelId = ref('')
const newApiKey = ref('')
const newBaseUrl = ref('')
const newUrlMode = ref('base_url')
const newTier = ref<'low' | 'mid' | 'high' | null>(null)
// User-picked tier wins over inference while the model id keeps changing.
const newTierDirty = ref(false)

const newContextWindow = ref('')
// User-typed window wins over inference while the model id keeps changing.
const newContextWindowDirty = ref(false)

// Tri-state thinking override (null = follow the global env default).
const newThinking = ref<boolean | null>(null)
const newReasoningEffort = ref<ReasoningEffort | null>(null)

watch([newProvider, newModelId], ([provider, modelId]) => {
  if (newTierDirty.value) return
  newTier.value = inferTier(provider, modelId)
})

watch([newProvider, newModelId], ([provider, modelId]) => {
  if (newContextWindowDirty.value || !provider || !modelId) return
  newContextWindow.value = String(inferContextWindow(provider, modelId))
})

// Clear the add-model form. Cancel used to only hide it, so the abandoned
// provider/model/API key silently seeded the next "add" attempt.
function resetAddForm() {
  newProvider.value = ''
  newModelId.value = ''
  newApiKey.value = ''
  newBaseUrl.value = ''
  newUrlMode.value = 'base_url'
  newTier.value = null
  newTierDirty.value = false
  newContextWindow.value = ''
  newContextWindowDirty.value = false
  newThinking.value = null
  newReasoningEffort.value = null
  showAddForm.value = false
  delete messages['__new__']
}

async function addConfig() {
  saving.value = '__new__'
  delete messages['__new__']
  try {
    const created = await agentStore.addModelConfig({
      provider: newProvider.value,
      model_id: newModelId.value,
      api_key: newApiKey.value || undefined,
      base_url: newBaseUrl.value || undefined,
      url_mode: newUrlMode.value,
      complexity_tier: newTier.value,
      context_window: newContextWindow.value ? Number(newContextWindow.value) : null,
      thinking_enabled: newThinking.value,
      reasoning_effort: newReasoningEffort.value,
    })
    editForms[created.config_id] = {
      model_id: created.model_id,
      api_key: '',
      base_url: created.base_url ?? '',
      url_mode: created.url_mode ?? 'base_url',
      complexity_tier: created.complexity_tier ?? inferTier(created.provider, created.model_id),
      context_window: created.context_window ? String(created.context_window) : String(inferContextWindow(created.provider, created.model_id)),
      thinking_enabled: created.thinking_enabled,
      reasoning_effort: created.reasoning_effort,
      tierDirty: false,
      windowDirty: false,
    }
    resetAddForm()
    messages['__new__'] = { ok: true, text: t('common.added') }
  } catch (e) {
    messages['__new__'] = { ok: false, text: e instanceof Error ? e.message : t('common.addFailed') }
  } finally {
    saving.value = null
  }
}

async function testNewConfig() {
  testing.value = '__new__'
  delete messages['__new__']
  try {
    const res = await modelConfigsApi.testConnection({
      provider: newProvider.value,
      model_id: newModelId.value,
      api_key: newApiKey.value,
      base_url: newBaseUrl.value || undefined,
      url_mode: newUrlMode.value,
    })
    messages['__new__'] = res.ok
      ? { ok: true, text: t('common.connectionOk') }
      : { ok: false, text: res.error || t('common.connectionFailed') }
  } catch (e) {
    messages['__new__'] = { ok: false, text: e instanceof Error ? e.message : t('common.testFailed') }
  } finally {
    testing.value = null
  }
}

// ── Integrations ───────────────────────────────────────────────────

interface ExtraField { key: string; label: string; placeholder: string; sensitive?: boolean }
interface IntegrationService { key: string; label: string; description: string; icon: any; placeholder: string; sensitive?: boolean; extraFields?: ExtraField[] }

// Computed so t() re-evaluates on locale switch — a plain init-time array
// froze the descriptions in whatever language was active at setup.
const integrationServices = computed<IntegrationService[]>(() => [
  { key: 'git', label: 'GitHub / Git', description: t('tokenConfig.gitDesc'), icon: GitBranch, placeholder: 'ghp_...' },
  { key: 'jira', label: 'Jira', description: t('tokenConfig.jiraDesc'), icon: BookOpen, placeholder: t('tokenConfig.apiToken'), extraFields: [{ key: 'jira:email', label: t('tokenConfig.email'), placeholder: 'you@example.com', sensitive: false }] },
  { key: 'confluence', label: 'Confluence', description: t('tokenConfig.confluenceDesc'), icon: Globe, placeholder: t('tokenConfig.apiToken') },
])

/** System-configured default base URLs from GET /api/integrations/defaults */
const integrationDefaults = reactive<Record<string, string>>({})

/** Saved token hints + base_urls keyed by service_key */
const savedKeys = reactive<Record<string, string>>({})
const savedBaseUrls = reactive<Record<string, string | null>>({})

/**
 * Project-scoped secrets (agent-configured) by exact service_key, e.g.
 * { secret_id, key_hint } for "git". The integrations tab shows these too.
 */
const projectSecretByKey = reactive<Record<string, { secret_id: string; key_hint: string | null }>>({})

/** Where each integration currently lives: 'user' | 'project' | 'both'. */
const integrationScopes = reactive<Record<string, 'user' | 'project' | 'both'>>({})

interface McpServerInfo {
  server_id: string
  slug: string
  name: string
  url: string | null
  transport: string
  enabled: boolean
  auth_type: string
  secret_ref: string | null
  /** Header name for auth_type 'header' (metadata, never the value). */
  auth_header_name: string | null
  has_secret: boolean
  /** Where the secret value must be stored for the runtime to resolve it. */
  secret_scope: 'project' | 'user'
  tool_allowlist: string[]
  tool_denylist: string[]
  scope: 'global' | 'project'
}
const mcpServers = ref<McpServerInfo[]>([])
const mcpLoading = ref(false)

// Inline "configure secret" writer for one MCP row.
const secretConfigFor = ref<string | null>(null)
const secretConfigValue = ref('')
const secretSaving = ref(false)

// Global MCP server add/edit form (project servers are file-managed).
const showMcpForm = ref(false)
const mcpSaving = ref(false)
const mcpTesting = ref<string | null>(null)
const mcpEditId = ref<string | null>(null)
const mcpMessage = reactive({ ok: true, text: '' })
const mcpForm = reactive({
  name: '',
  slug: '',
  url: '',
  transport: 'auto',
  auth_type: 'none',
  secret_ref: '',
  auth_header_name: '',
  enabled: true,
})

// slug / secret key are derived from the name — the form asks only for the
// name, so a new server needs one field instead of three. Editing keeps the
// stored values (renaming must not orphan the secret saved under the old key
// or the mcp:<slug> markers in agent frontmatter).
const mcpDerivedSlug = computed(() => {
  if (mcpEditId.value) return mcpForm.slug
  return deriveSlug(mcpForm.name)
})
const mcpDerivedSecretRef = computed(() => mcpForm.secret_ref || `mcp:${mcpDerivedSlug.value}`)

function deriveSlug(name: string): string {
  const base = name
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '')
    .slice(0, 90)
  if (base) return base
  // Non-Latin names (e.g. Chinese) slugify to nothing and the API rejects an
  // empty slug — fall back to a short random id so save never needs a manual
  // slug field.
  if (!name.trim()) return ''
  return `mcp-${Math.random().toString(36).slice(2, 8)}`
}

function openMcpForm(server?: McpServerInfo) {
  mcpEditId.value = server?.server_id ?? null
  mcpForm.name = server?.name ?? ''
  mcpForm.slug = server?.slug ?? ''
  mcpForm.url = server?.url ?? ''
  mcpForm.transport = server?.transport ?? 'auto'
  mcpForm.auth_type = server?.auth_type ?? 'none'
  mcpForm.secret_ref = server?.secret_ref ?? ''
  mcpForm.auth_header_name = server?.auth_header_name ?? ''
  mcpForm.enabled = server?.enabled ?? true
  mcpMessage.text = ''
  showMcpForm.value = true
}

function cancelMcpForm() {
  showMcpForm.value = false
}

async function saveMcpServer() {
  mcpSaving.value = true
  mcpMessage.ok = true
  mcpMessage.text = ''
  try {
    const slug = mcpDerivedSlug.value
    const body = {
      slug,
      name: mcpForm.name.trim() || null,
      url: mcpForm.url.trim() || null,
      transport: mcpForm.transport,
      auth_type: mcpForm.auth_type,
      secret_ref: mcpForm.auth_type !== 'none' ? mcpDerivedSecretRef.value : null,
      // Global CRUD has no project context — UI-managed rows resolve from
      // user_tokens, so declare that scope explicitly.
      secret_scope: 'user' as const,
      auth_header_name: mcpForm.auth_header_name.trim() || null,
      enabled: mcpForm.enabled,
    }
    if (mcpEditId.value) {
      await apiFetch(`/api/mcp/servers/${mcpEditId.value}`, { method: 'PUT', body: JSON.stringify(body) })
    } else {
      await apiFetch('/api/mcp/servers', { method: 'POST', body: JSON.stringify(body) })
    }
    mcpMessage.ok = true
    mcpMessage.text = t('common.saved')
    showMcpForm.value = false
    await loadMcpServers()
  } catch (e) {
    mcpMessage.ok = false
    mcpMessage.text = e instanceof Error ? e.message : t('common.saveFailed')
  } finally {
    mcpSaving.value = false
  }
}

async function testMcpServer(server: McpServerInfo) {
  mcpTesting.value = server.server_id
  mcpMessage.ok = true
  mcpMessage.text = ''
  try {
    // Send the current project so project-scoped secrets resolve the same
    // way they do at conversation time (the backend used a fake project id).
    const res = await apiFetch<{ ok: boolean; error?: string; tools?: number; code?: string }>(
      `/api/mcp/servers/${server.server_id}/test`,
      {
        method: 'POST',
        body: JSON.stringify({ project_id: projectStore.currentProject?.project_id ?? null }),
      }
    )
    mcpMessage.ok = res.ok
    if (res.ok) {
      mcpMessage.text = t('tokenConfig.connectionOkTools', { count: res.tools ?? 0 })
    } else if (res.code === 'SECRET_MISSING') {
      mcpMessage.text = t('tokenConfig.secretMissingError', { key: server.secret_ref || '' })
    } else {
      mcpMessage.text = res.error || t('common.connectionFailed')
    }
  } catch (e) {
    mcpMessage.ok = false
    mcpMessage.text = e instanceof Error ? e.message : t('common.testFailed')
  } finally {
    mcpTesting.value = null
  }
}

function toggleSecretConfig(server: McpServerInfo) {
  if (secretConfigFor.value === server.server_id) {
    secretConfigFor.value = null
    secretConfigValue.value = ''
  } else {
    secretConfigFor.value = server.server_id
    secretConfigValue.value = ''
  }
}

async function saveSecretValue(server: McpServerInfo) {
  const refKey = (server.secret_ref || '').trim()
  const value = secretConfigValue.value
  if (!refKey || !value) return
  secretSaving.value = true
  try {
    if (server.secret_scope === 'user') {
      await apiFetch(`/api/tokens/${encodeURIComponent(refKey)}`, {
        method: 'PUT',
        body: JSON.stringify({ value }),
      })
    } else {
      const projectId = projectStore.currentProject?.project_id
      if (!projectId) throw new Error(t('tokenConfig.secretNoProject'))
      const existing = (await listProjectSecrets(projectId)).find(
        (s) => s.service_key === refKey && !s.environment
      )
      if (existing) {
        await updateProjectSecret(projectId, existing.secret_id, { value })
      } else {
        await createProjectSecret(projectId, { service_key: refKey, value })
      }
    }
    mcpMessage.ok = true
    mcpMessage.text = t('tokenConfig.secretSaved')
    secretConfigFor.value = null
    secretConfigValue.value = ''
    await loadMcpServers()
  } catch (e) {
    mcpMessage.ok = false
    mcpMessage.text = e instanceof Error ? e.message : t('common.saveFailed')
  } finally {
    secretSaving.value = false
  }
}

async function deleteMcpServer(server: McpServerInfo) {
  if (!window.confirm(t('tokenConfig.deleteConfirm', { name: server.name }))) return
  mcpMessage.ok = true
  mcpMessage.text = ''
  try {
    await apiFetch(`/api/mcp/servers/${server.server_id}`, { method: 'DELETE' })
    mcpMessage.ok = true
    mcpMessage.text = t('common.deleted')
    await loadMcpServers()
  } catch (e) {
    mcpMessage.ok = false
    mcpMessage.text = e instanceof Error ? e.message : t('common.deleteFailed')
  }
}

// ── Email servers (IMAP/SMTP, one row per mailbox) ─────────────────

interface EmailServerInfo {
  email_server_id: string
  slug: string
  display_name: string | null
  imap_host: string
  imap_port: number
  imap_security: string
  smtp_host: string
  smtp_port: number
  smtp_security: string
  username: string
  key_hint: string | null
  allow_private_network: boolean
  enabled: boolean
}

const emailServers = ref<EmailServerInfo[]>([])
const emailLoading = ref(false)
const showEmailForm = ref(false)
const emailSaving = ref(false)
const emailTesting = ref<string | null>(null)
const emailEditId = ref<string | null>(null)
const emailMessage = reactive({ ok: true, text: '' })
const emailForm = reactive({
  display_name: '',
  slug: '',
  imap_host: '',
  imap_port: 993,
  imap_security: 'ssl',
  smtp_host: '',
  smtp_port: 587,
  smtp_security: 'starttls',
  username: '',
  password: '',
  allow_private_network: false,
  enabled: true,
})

const emailFormReady = computed(() =>
  emailForm.slug.trim() &&
  emailForm.imap_host.trim() &&
  emailForm.smtp_host.trim() &&
  emailForm.username.trim() &&
  // Creating needs the password; editing may keep the stored one.
  (emailEditId.value !== null || emailForm.password !== '')
)

function openEmailForm(server?: EmailServerInfo) {
  emailEditId.value = server?.email_server_id ?? null
  emailForm.display_name = server?.display_name ?? ''
  emailForm.slug = server?.slug ?? ''
  emailForm.imap_host = server?.imap_host ?? ''
  emailForm.imap_port = server?.imap_port ?? 993
  emailForm.imap_security = server?.imap_security ?? 'ssl'
  emailForm.smtp_host = server?.smtp_host ?? ''
  emailForm.smtp_port = server?.smtp_port ?? 587
  emailForm.smtp_security = server?.smtp_security ?? 'starttls'
  emailForm.username = server?.username ?? ''
  // Never prefill: the password is write-only, empty means "keep stored".
  emailForm.password = ''
  emailForm.allow_private_network = server?.allow_private_network ?? false
  emailForm.enabled = server?.enabled ?? true
  emailMessage.text = ''
  showEmailForm.value = true
}

function cancelEmailForm() {
  showEmailForm.value = false
}

async function loadEmailServers() {
  emailLoading.value = true
  try {
    emailServers.value = await apiFetch<EmailServerInfo[]>('/api/email/servers')
  } catch {
    emailServers.value = []
  } finally {
    emailLoading.value = false
  }
}

async function saveEmailServer() {
  emailSaving.value = true
  emailMessage.ok = true
  emailMessage.text = ''
  try {
    const body = {
      slug: emailForm.slug.trim(),
      display_name: emailForm.display_name.trim() || null,
      imap_host: emailForm.imap_host.trim(),
      imap_port: emailForm.imap_port,
      imap_security: emailForm.imap_security,
      smtp_host: emailForm.smtp_host.trim(),
      smtp_port: emailForm.smtp_port,
      smtp_security: emailForm.smtp_security,
      username: emailForm.username.trim(),
      // Omitted on edit when empty — the API keeps the stored password.
      password: emailForm.password || null,
      allow_private_network: emailForm.allow_private_network,
      enabled: emailForm.enabled,
    }
    if (emailEditId.value) {
      await apiFetch(`/api/email/servers/${emailEditId.value}`, { method: 'PUT', body: JSON.stringify(body) })
    } else {
      await apiFetch('/api/email/servers', { method: 'POST', body: JSON.stringify(body) })
    }
    emailMessage.ok = true
    emailMessage.text = t('common.saved')
    showEmailForm.value = false
    await loadEmailServers()
  } catch (e) {
    emailMessage.ok = false
    emailMessage.text = e instanceof Error ? e.message : t('common.saveFailed')
  } finally {
    emailSaving.value = false
  }
}

async function testEmailServer(server: EmailServerInfo) {
  emailTesting.value = server.email_server_id
  emailMessage.ok = true
  emailMessage.text = ''
  try {
    const res = await apiFetch<{ ok: boolean; imap?: { ok: boolean; note?: string; error?: string }; smtp?: { ok: boolean; note?: string; error?: string } }>(
      `/api/email/servers/${server.email_server_id}/test`,
      { method: 'POST' }
    )
    if (res.ok) {
      emailMessage.ok = true
      emailMessage.text = t('tokenConfig.emailTestOk')
    } else if (res.imap && !res.imap.ok) {
      emailMessage.ok = false
      emailMessage.text = t('tokenConfig.emailTestImapFail', { error: res.imap.error || t('common.connectionFailed') })
    } else {
      emailMessage.ok = false
      emailMessage.text = t('tokenConfig.emailTestSmtpFail', { error: res.smtp?.error || t('common.connectionFailed') })
    }
  } catch (e) {
    emailMessage.ok = false
    emailMessage.text = e instanceof Error ? e.message : t('common.testFailed')
  } finally {
    emailTesting.value = null
  }
}

async function deleteEmailServer(server: EmailServerInfo) {
  if (!window.confirm(t('tokenConfig.deleteConfirm', { name: server.display_name || server.slug }))) return
  emailMessage.ok = true
  emailMessage.text = ''
  try {
    await apiFetch(`/api/email/servers/${server.email_server_id}`, { method: 'DELETE' })
    emailMessage.ok = true
    emailMessage.text = t('common.deleted')
    await loadEmailServers()
  } catch (e) {
    emailMessage.ok = false
    emailMessage.text = e instanceof Error ? e.message : t('common.deleteFailed')
  }
}

// ── QQ / 企业微信 渠道应用 + 群绑定 ────────────────────────────────

interface ChannelAppInfo {
  channel_app_id: string
  platform: 'qq' | 'wecom'
  slug: string
  display_name: string | null
  app_id: string | null
  external_agent_id: string | null
  key_hint: string | null
  hook_url: string
  enabled: boolean
}

interface ChannelBindingInfo {
  channel_binding_id: string
  channel_app_id: string
  project_id: string
  external_group_id: string
  display_name: string | null
  agent_slug: string | null
  conversation_id: string | null
  inbound_enabled: boolean
  trigger_on_mention: boolean
  enabled: boolean
}

const channelApps = ref<ChannelAppInfo[]>([])
const channelBindings = ref<ChannelBindingInfo[]>([])
const channelLoading = ref(false)
const bindingLoading = ref(false)
const showChannelForm = ref(false)
const showBindingForm = ref(false)
const channelSaving = ref(false)
const bindingSaving = ref(false)
const channelTesting = ref<string | null>(null)
const channelEditId = ref<string | null>(null)
const bindingEditId = ref<string | null>(null)
const channelMessage = reactive({ ok: true, text: '' })
const bindingMessage = reactive({ ok: true, text: '' })

const channelForm = reactive({
  platform: 'qq' as 'qq' | 'wecom',
  display_name: '',
  slug: '',
  app_id: '',
  external_agent_id: '',
  secret: '',
  token: '',
  public_key: '',
  corpsecret: '',
  receive_token: '',
  encoding_aes_key: '',
  enabled: true,
})

const bindingForm = reactive({
  channel_app_id: '',
  project_id: '',
  external_group_id: '',
  display_name: '',
  agent_slug: '',
  inbound_enabled: true,
  trigger_on_mention: true,
  enabled: true,
})

const channelFormReady = computed(() => {
  if (!channelForm.slug.trim() || !channelForm.app_id.trim()) return false
  // Creating needs the platform secrets; editing may keep the stored ones.
  if (channelEditId.value !== null) return true
  if (channelForm.platform === 'qq') {
    return channelForm.secret !== '' && channelForm.public_key !== ''
  }
  return (
    channelForm.external_agent_id.trim() !== '' &&
    channelForm.corpsecret !== '' &&
    channelForm.receive_token !== '' &&
    channelForm.encoding_aes_key !== ''
  )
})

const bindingFormReady = computed(
  () =>
    bindingForm.channel_app_id !== '' &&
    bindingForm.project_id !== '' &&
    bindingForm.external_group_id.trim() !== ''
)

function openChannelForm(app?: ChannelAppInfo) {
  channelEditId.value = app?.channel_app_id ?? null
  channelForm.platform = app?.platform ?? 'qq'
  channelForm.display_name = app?.display_name ?? ''
  channelForm.slug = app?.slug ?? ''
  channelForm.app_id = app?.app_id ?? ''
  channelForm.external_agent_id = app?.external_agent_id ?? ''
  // Secrets are write-only: empty on edit means "keep stored".
  channelForm.secret = ''
  channelForm.token = ''
  channelForm.public_key = ''
  channelForm.corpsecret = ''
  channelForm.receive_token = ''
  channelForm.encoding_aes_key = ''
  channelForm.enabled = app?.enabled ?? true
  channelMessage.text = ''
  showChannelForm.value = true
}

function cancelChannelForm() {
  showChannelForm.value = false
}

async function loadChannelApps() {
  channelLoading.value = true
  try {
    channelApps.value = await apiFetch<ChannelAppInfo[]>('/api/channel/apps')
  } catch {
    channelApps.value = []
  } finally {
    channelLoading.value = false
  }
}

async function saveChannelApp() {
  channelSaving.value = true
  channelMessage.ok = true
  channelMessage.text = ''
  try {
    const body = {
      platform: channelForm.platform,
      slug: channelForm.slug.trim(),
      display_name: channelForm.display_name.trim() || null,
      app_id: channelForm.app_id.trim() || null,
      external_agent_id: channelForm.external_agent_id.trim() || null,
      // Omitted on edit when empty — the API keeps the stored secrets.
      secret: channelForm.secret || null,
      token: channelForm.token || null,
      public_key: channelForm.public_key || null,
      corpsecret: channelForm.corpsecret || null,
      receive_token: channelForm.receive_token || null,
      encoding_aes_key: channelForm.encoding_aes_key || null,
      enabled: channelForm.enabled,
    }
    if (channelEditId.value) {
      await apiFetch(`/api/channel/apps/${channelEditId.value}`, { method: 'PUT', body: JSON.stringify(body) })
    } else {
      await apiFetch('/api/channel/apps', { method: 'POST', body: JSON.stringify(body) })
    }
    channelMessage.ok = true
    channelMessage.text = t('common.saved')
    showChannelForm.value = false
    await loadChannelApps()
  } catch (e) {
    channelMessage.ok = false
    channelMessage.text = e instanceof Error ? e.message : t('common.saveFailed')
  } finally {
    channelSaving.value = false
  }
}

async function testChannelApp(app: ChannelAppInfo) {
  channelTesting.value = app.channel_app_id
  channelMessage.ok = true
  channelMessage.text = ''
  try {
    const res = await apiFetch<{ ok: boolean; note?: string; error?: string }>(
      `/api/channel/apps/${app.channel_app_id}/test`,
      { method: 'POST' }
    )
    if (res.ok) {
      channelMessage.ok = true
      channelMessage.text = t('tokenConfig.channelTestOk')
    } else {
      channelMessage.ok = false
      channelMessage.text = t('tokenConfig.channelTestFail', { error: res.error || t('common.connectionFailed') })
    }
  } catch (e) {
    channelMessage.ok = false
    channelMessage.text = e instanceof Error ? e.message : t('common.testFailed')
  } finally {
    channelTesting.value = null
  }
}

async function deleteChannelApp(app: ChannelAppInfo) {
  if (!window.confirm(t('tokenConfig.deleteConfirm', { name: app.display_name || app.slug }))) return
  channelMessage.ok = true
  channelMessage.text = ''
  try {
    await apiFetch(`/api/channel/apps/${app.channel_app_id}`, { method: 'DELETE' })
    channelMessage.ok = true
    channelMessage.text = t('common.deleted')
    await Promise.all([loadChannelApps(), loadChannelBindings()])
  } catch (e) {
    channelMessage.ok = false
    channelMessage.text = e instanceof Error ? e.message : t('common.deleteFailed')
  }
}

async function copyHookUrl(app: ChannelAppInfo) {
  try {
    await navigator.clipboard.writeText(app.hook_url)
    channelMessage.ok = true
    channelMessage.text = t('tokenConfig.channelHookCopied')
  } catch {
    channelMessage.ok = false
    channelMessage.text = app.hook_url
  }
}

function openBindingForm(binding?: ChannelBindingInfo) {
  bindingEditId.value = binding?.channel_binding_id ?? null
  bindingForm.channel_app_id = binding?.channel_app_id ?? ''
  bindingForm.project_id = binding?.project_id ?? projectStore.currentProject?.project_id ?? ''
  bindingForm.external_group_id = binding?.external_group_id ?? ''
  bindingForm.display_name = binding?.display_name ?? ''
  bindingForm.agent_slug = binding?.agent_slug ?? ''
  bindingForm.inbound_enabled = binding?.inbound_enabled ?? true
  bindingForm.trigger_on_mention = binding?.trigger_on_mention ?? true
  bindingForm.enabled = binding?.enabled ?? true
  bindingMessage.text = ''
  showBindingForm.value = true
}

function cancelBindingForm() {
  showBindingForm.value = false
}

async function loadChannelBindings() {
  bindingLoading.value = true
  try {
    channelBindings.value = await apiFetch<ChannelBindingInfo[]>('/api/channel/bindings')
  } catch {
    channelBindings.value = []
  } finally {
    bindingLoading.value = false
  }
}

async function saveBinding() {
  bindingSaving.value = true
  bindingMessage.ok = true
  bindingMessage.text = ''
  try {
    const body = {
      channel_app_id: bindingForm.channel_app_id,
      project_id: bindingForm.project_id,
      external_group_id: bindingForm.external_group_id.trim(),
      display_name: bindingForm.display_name.trim() || null,
      agent_slug: bindingForm.agent_slug.trim() || null,
      inbound_enabled: bindingForm.inbound_enabled,
      trigger_on_mention: bindingForm.trigger_on_mention,
      enabled: bindingForm.enabled,
    }
    if (bindingEditId.value) {
      await apiFetch(`/api/channel/bindings/${bindingEditId.value}`, { method: 'PUT', body: JSON.stringify(body) })
    } else {
      await apiFetch('/api/channel/bindings', { method: 'POST', body: JSON.stringify(body) })
    }
    bindingMessage.ok = true
    bindingMessage.text = t('common.saved')
    showBindingForm.value = false
    await loadChannelBindings()
  } catch (e) {
    bindingMessage.ok = false
    bindingMessage.text = e instanceof Error ? e.message : t('common.saveFailed')
  } finally {
    bindingSaving.value = false
  }
}

async function deleteBinding(binding: ChannelBindingInfo) {
  if (!window.confirm(t('tokenConfig.deleteConfirm', { name: binding.display_name || binding.external_group_id }))) return
  bindingMessage.ok = true
  bindingMessage.text = ''
  try {
    await apiFetch(`/api/channel/bindings/${binding.channel_binding_id}`, { method: 'DELETE' })
    bindingMessage.ok = true
    bindingMessage.text = t('common.deleted')
    await loadChannelBindings()
  } catch (e) {
    bindingMessage.ok = false
    bindingMessage.text = e instanceof Error ? e.message : t('common.deleteFailed')
  }
}

/** Services the user has configured (user_tokens and/or project_secrets) */
const configuredIntegrationKeys = ref<Set<string>>(new Set())

const configuredIntegrations = computed(() =>
  integrationServices.value.filter(s => configuredIntegrationKeys.value.has(s.key))
)

const availableToAdd = computed(() =>
  integrationServices.value.filter(s => !configuredIntegrationKeys.value.has(s.key))
)

const formValues = reactive<Record<string, string>>({})

async function loadIntegrationDefaults() {
  try {
    const data = await apiFetch<Record<string, string>>('/api/integrations/defaults')
    Object.assign(integrationDefaults, data)
  } catch { /* ignore */ }
}

async function loadIntegrationTokens() {
  try {
    const data = await apiFetch<Array<{ service_key: string; key_hint: string; base_url: string | null }>>('/api/tokens')
    // Project-scoped secrets (agent-configured integrations) — shown alongside user tokens.
    let projectSecrets: ProjectSecret[] = []
    const projectId = projectStore.currentProject?.project_id
    if (projectId) {
      try { projectSecrets = await listProjectSecrets(projectId) } catch { /* ignore */ }
    }
    const projectByKey = new Map<string, ProjectSecret>()
    for (const s of projectSecrets) {
      if (s.environment) continue  // env-scoped keys (kong:dev) are not integrations
      projectByKey.set(s.service_key, s)
    }

    const llmProviders = ['anthropic', 'openai', 'azure_openai', 'google_gemini']
    const configured = new Set<string>()
    // Services with ANY user_tokens row, main key or extra field. Scope
    // detection must use this: a lone "jira:email" is user-scoped data, and
    // reading only savedKeys["jira"] would label the whole service "project"
    // and make saveIntegration drop the typed token without an API call.
    const configuredInUser = new Set<string>()
    // The project counterpart of configuredInUser: an agent-created
    // project_secrets row may hold only "jira:email". Counting it keeps the
    // service out of the "add" list and labels its scope correctly.
    const configuredInProject = new Set<string>()
    for (const k of Object.keys(projectSecretByKey)) delete projectSecretByKey[k]
    for (const k of Object.keys(integrationScopes)) delete integrationScopes[k]
    // Drop stale hints from earlier sessions (e.g. token deleted elsewhere)
    // so scope detection reflects the current DB state.
    const freshKeys = new Set(data.map(t => t.service_key))
    for (const k of Object.keys(savedKeys)) {
      if (!freshKeys.has(k)) delete savedKeys[k]
    }
    for (const k of Object.keys(savedBaseUrls)) {
      if (!freshKeys.has(k)) delete savedBaseUrls[k]
    }
    for (const t of data) {
      if (llmProviders.includes(t.service_key.split(':')[0])) continue
      savedKeys[t.service_key] = t.key_hint
      savedBaseUrls[t.service_key] = t.base_url
      // Map sub-keys (e.g. "jira:email") back to their parent service
      const parentKey = t.service_key.split(':')[0]
      if (integrationServices.value.some(s => s.key === parentKey)) {
        configured.add(parentKey)
        configuredInUser.add(parentKey)
      }
    }
    // Project-scoped integrations: main key + extra fields map back to the service.
    for (const svc of integrationServices.value) {
      const main = projectByKey.get(svc.key)
      if (main) {
        configured.add(svc.key)
        configuredInProject.add(svc.key)
        projectSecretByKey[svc.key] = { secret_id: main.secret_id, key_hint: main.key_hint }
      }
      for (const field of svc.extraFields ?? []) {
        const pf = projectByKey.get(field.key)
        if (pf) {
          projectSecretByKey[field.key] = { secret_id: pf.secret_id, key_hint: pf.key_hint }
          configured.add(svc.key)
          configuredInProject.add(svc.key)
        }
      }
    }
    for (const key of configured) {
      const hasUser = configuredInUser.has(key)
      const hasProject = configuredInProject.has(key)
      integrationScopes[key] = hasUser && hasProject ? 'both' : hasUser ? 'user' : 'project'
    }
    configuredIntegrationKeys.value = configured
    // Pre-fill base_url form values from saved data
    for (const svc of integrationServices.value) {
      if (savedBaseUrls[svc.key]) {
        formValues[svc.key + ':base_url'] = savedBaseUrls[svc.key]!
      }
    }
  } catch { /* ignore */ }
}

async function loadMcpServers() {
  const projectId = projectStore.currentProject?.project_id
  if (!projectId) {
    mcpServers.value = []
    return
  }
  mcpLoading.value = true
  try {
    mcpServers.value = await apiFetch<McpServerInfo[]>(`/api/projects/${projectId}/mcp-servers`)
  } catch {
    mcpServers.value = []
  } finally {
    mcpLoading.value = false
  }
}

async function saveIntegration(svc: IntegrationService) {
  saving.value = svc.key
  delete messages[svc.key]
  try {
    const projectId = projectStore.currentProject?.project_id
    const scope = integrationScopes[svc.key]
    // user scope (user | both) writes user_tokens; project scope (project | both) writes project_secrets
    const toUser = scope !== 'project'
    // A project-scoped service may have only an extra field stored (an agent
    // can save "jira:email" on its own). Gating this on the main secret would
    // run neither branch and still report success, silently dropping the
    // token the user typed.
    const toProject = scope !== 'user' && !!projectId
    const baseUrlVal = formValues[svc.key + ':base_url'] ?? ''
    // Snapshot the value first: the user branch clears the input below, and
    // the project branch must still see what was typed .
    const tokenVal = formValues[svc.key] ?? ''
    if (toUser) {
      // Save token value (or keep existing if empty)
      if (tokenVal) {
        const res = await apiFetch<{ key_hint: string }>(`/api/tokens/${svc.key}`, {
          method: 'PUT',
          body: JSON.stringify({ value: tokenVal, base_url: baseUrlVal || null }),
        })
        savedKeys[svc.key] = res.key_hint
      } else {
        // Update base_url only, keep existing token
        await apiFetch(`/api/tokens/${svc.key}`, {
          method: 'PUT',
          body: JSON.stringify({ base_url: baseUrlVal || null }),
        })
      }
      savedBaseUrls[svc.key] = baseUrlVal || null
    }
    // Project-scoped copy of the value, when the integration also lives there.
    // this used formValues[svc.key], which the user branch above
    // just cleared — on 'both' scope the project secret was overwritten with
    // an empty string. Use the snapshot taken before the user branch ran.
    if (toProject && tokenVal) {
      const existing = projectSecretByKey[svc.key]
      if (existing) {
        const res = await updateProjectSecret(projectId!, existing.secret_id, {
          value: tokenVal,
        })
        existing.key_hint = res.key_hint
      } else {
        const res = await createProjectSecret(projectId!, {
          service_key: svc.key,
          value: tokenVal,
        })
        projectSecretByKey[svc.key] = { secret_id: res.secret_id, key_hint: res.key_hint }
      }
    }
    // Save extra fields (e.g. jira:email) into the same scopes as the parent
    if (svc.extraFields) {
      for (const field of svc.extraFields) {
        if (!formValues[field.key]) continue
        if (toUser) {
          const res = await apiFetch<{ key_hint: string }>(`/api/tokens/${field.key}`, {
            method: 'PUT',
            body: JSON.stringify({ value: formValues[field.key] }),
          })
          savedKeys[field.key] = res.key_hint
        }
        if (toProject) {
          const existing = projectSecretByKey[field.key]
          if (existing) {
            const res = await updateProjectSecret(projectId!, existing.secret_id, { value: formValues[field.key] })
            existing.key_hint = res.key_hint
          } else {
            const res = await createProjectSecret(projectId!, { service_key: field.key, value: formValues[field.key] })
            projectSecretByKey[field.key] = { secret_id: res.secret_id, key_hint: res.key_hint }
          }
        }
        formValues[field.key] = ''
      }
    }
    // Clear the token only after every target scope accepted it. Clearing it
    // inside the user branch lost the value when the later project write
    // failed: the retry found an empty input, skipped both branches, and still
    // reported "saved" while the project secret was never written.
    if (tokenVal) formValues[svc.key] = ''
    messages[svc.key] = { ok: true, text: t('common.saved') }
  } catch (e) {
    messages[svc.key] = { ok: false, text: e instanceof Error ? e.message : t('common.saveFailed') }
  } finally {
    saving.value = null
  }
}

async function testService(key: string) {
  testing.value = key
  delete messages[key]
  try {
    const svc = integrationServices.value.find(s => s.key === key)
    const scope = integrationScopes[key]
    if (svc && formValues[svc.key]) {
      await saveIntegration(svc)
      if (messages[svc.key] && !messages[svc.key].ok) return
    } else if (scope !== 'project' && !savedKeys[key]) {
      messages[key] = { ok: false, text: t('tokenConfig.pleaseFillToken') }
      return
    }
    const projectId = projectStore.currentProject?.project_id
    const projectSecret = projectSecretByKey[key]
    let res: { ok: boolean; error?: string }
    if (scope === 'project' && projectSecret && projectId) {
      res = await apiFetch<{ ok: boolean; error?: string }>(
        `/api/projects/${projectId}/secrets/${projectSecret.secret_id}/test`,
        { method: 'POST' }
      )
    } else {
      res = await apiFetch<{ ok: boolean; error?: string }>(`/api/tokens/${key}/test`, { method: 'POST' })
    }
    messages[key] = res.ok
      ? { ok: true, text: t('common.connectionOk') }
      : { ok: false, text: res.error || t('common.connectionFailed') }
  } catch (e) {
    messages[key] = { ok: false, text: e instanceof Error ? e.message : t('common.testFailed') }
  } finally {
    testing.value = null
  }
}

/** A "both"-scoped delete removes two rows in sequence. If the second call
 *  fails, retrying finds the first already gone — a 404 must count as done,
 *  or the local state can never be cleaned up (and the project secret never
 *  deleted) from the UI. */
function ignoreGone(p: Promise<unknown>): Promise<unknown> {
  return p.catch((e) => {
    if (!(e instanceof ApiError) || e.status !== 404) throw e
  })
}

async function deleteIntegration(key: string) {
  saving.value = key
  delete messages[key]
  try {
    const projectId = projectStore.currentProject?.project_id
    const scope = integrationScopes[key]
    const svc = integrationServices.value.find(s => s.key === key)
    // Delete the user token(s) when the integration lives there
    if (scope !== 'project') {
      await ignoreGone(apiFetch(`/api/tokens/${key}`, { method: 'DELETE' }))
      if (svc?.extraFields) {
        for (const field of svc.extraFields) {
          if (savedKeys[field.key]) {
            await ignoreGone(apiFetch(`/api/tokens/${field.key}`, { method: 'DELETE' }))
          }
        }
      }
    }
    // Delete the project secret(s) when the integration lives there
    if (scope !== 'user' && projectId) {
      const main = projectSecretByKey[key]
      if (main) {
        await ignoreGone(deleteProjectSecret(projectId, main.secret_id))
      }
      for (const field of svc?.extraFields ?? []) {
        const pf = projectSecretByKey[field.key]
        if (pf) {
          await deleteProjectSecret(projectId, pf.secret_id).catch(() => {})
        }
      }
    }
    // Clean up local state
    delete savedKeys[key]
    delete savedBaseUrls[key]
    delete formValues[key]
    delete formValues[key + ':base_url']
    delete projectSecretByKey[key]
    delete integrationScopes[key]
    if (svc?.extraFields) {
      for (const field of svc.extraFields) {
        delete savedKeys[field.key]
        delete formValues[field.key]
        delete projectSecretByKey[field.key]
      }
    }
    configuredIntegrationKeys.value = new Set(
      [...configuredIntegrationKeys.value].filter(k => k !== key)
    )
    messages[key] = { ok: true, text: t('common.deleted') }
  } catch (e) {
    messages[key] = { ok: false, text: e instanceof Error ? e.message : t('common.deleteFailed') }
  } finally {
    saving.value = null
  }
}

// ── Add New Integration ────────────────────────────────────────────

const showAddIntegrationForm = ref(false)
const newIntegrationKey = ref('')

const newIntegrationService = computed(() =>
  integrationServices.value.find(s => s.key === newIntegrationKey.value)
)

function cancelAddIntegration() {
  showAddIntegrationForm.value = false
  if (newIntegrationKey.value) {
    // The form binds token, base_url and every extra field to formValues —
    // leaving any of them behind would pre-fill (and silently save) the next
    // attempt.
    delete formValues[newIntegrationKey.value]
    delete formValues[newIntegrationKey.value + ':base_url']
    for (const field of newIntegrationService.value?.extraFields ?? []) {
      delete formValues[field.key]
    }
  }
  newIntegrationKey.value = ''
  delete messages['__new_integration__']
}

async function addIntegration() {
  const key = newIntegrationKey.value
  if (!key || !formValues[key]) return
  saving.value = '__new_integration__'
  delete messages['__new_integration__']
  try {
    const baseUrlVal = formValues[key + ':base_url'] ?? ''
    const res = await apiFetch<{ key_hint: string }>(`/api/tokens/${key}`, {
      method: 'PUT',
      body: JSON.stringify({ value: formValues[key], base_url: baseUrlVal || null }),
    })
    savedKeys[key] = res.key_hint
    savedBaseUrls[key] = baseUrlVal || null
    // Save extra fields
    const svc = newIntegrationService.value
    if (svc?.extraFields) {
      for (const field of svc.extraFields) {
        if (formValues[field.key]) {
          const fieldRes = await apiFetch<{ key_hint: string }>(`/api/tokens/${field.key}`, {
            method: 'PUT',
            body: JSON.stringify({ value: formValues[field.key] }),
          })
          savedKeys[field.key] = fieldRes.key_hint
        }
      }
    }
    configuredIntegrationKeys.value = new Set([...configuredIntegrationKeys.value, key])
    integrationScopes[key] = 'user'  // new integrations always go to user_tokens
    // Reset add form
    formValues[key] = ''
    delete formValues[key + ':base_url']
    if (svc?.extraFields) {
      for (const field of svc.extraFields) {
        delete formValues[field.key]
      }
    }
    newIntegrationKey.value = ''
    showAddIntegrationForm.value = false
    messages['__new_integration__'] = { ok: true, text: t('common.added') }
  } catch (e) {
    messages['__new_integration__'] = { ok: false, text: e instanceof Error ? e.message : t('common.addFailed') }
  } finally {
    saving.value = null
  }
}

async function testNewIntegration() {
  const key = newIntegrationKey.value
  if (!key || !formValues[key]) return
  testing.value = '__new_integration__'
  delete messages['__new_integration__']
  try {
    // Save first, then test
    await addIntegration()
    if (messages['__new_integration__']?.ok) {
      const res = await apiFetch<{ ok: boolean; error?: string }>(`/api/tokens/${key}/test`, { method: 'POST' })
      messages['__new_integration__'] = res.ok
        ? { ok: true, text: t('common.connectionOk') }
        : { ok: false, text: res.error || t('common.connectionFailed') }
    }
  } catch (e) {
    messages['__new_integration__'] = { ok: false, text: e instanceof Error ? e.message : t('common.testFailed') }
  } finally {
    testing.value = null
  }
}

// ── Lifecycle ──────────────────────────────────────────────────────

function onKeydown(e: KeyboardEvent) { if (e.key === 'Escape') emit('close') }

onMounted(async () => {
  await agentStore.fetchModelConfigs()
  initEditForms()
  loadIntegrationDefaults()
  // This modal also renders on the standalone /settings/tokens route, where
  // AppLayout never ran — without an active project the MCP list and the
  // project-scoped secrets load as empty on a cold visit.
  await projectStore.ensureCurrentProject()
  loadIntegrationTokens()
  loadMcpServers()
  loadEmailServers()
  loadChannelApps()
  loadChannelBindings()
  document.addEventListener('keydown', onKeydown)
})
onUnmounted(() => document.removeEventListener('keydown', onKeydown))
</script>

<style scoped>
/* ── Frame ──────────────────────────────────────────────────────────────
   Wider dialog, heading + one-line subtitle, icon tabs. Body rules below
   override the shared .token-* rules in layout.css (scoped wins on ties). */
.token-config-modal {
  width: min(760px, 95vw);
  padding: 24px 28px;
}
.token-config-modal .modal-header {
  margin-bottom: 18px;
}
.modal-heading {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}
.modal-title {
  font-size: var(--text-xl);
  letter-spacing: -0.02em;
}
.modal-subtitle {
  margin: 0;
  font-size: var(--text-md);
  color: var(--text-secondary);
}
.modal-header-icon {
  width: 40px;
  height: 40px;
  border-radius: var(--radius-lg);
  background: linear-gradient(135deg, rgba(107, 159, 255, 0.22), rgba(139, 92, 246, 0.22));
  border: 1px solid rgba(107, 159, 255, 0.28);
}

.token-tabs {
  gap: 4px;
  margin-bottom: 16px;
}
.token-tab {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  font-size: var(--text-md);
  padding: 8px 14px;
}
.token-tab.active svg {
  color: var(--accent);
}

/* ── Rows ──────────────────────────────────────────────────────────────── */
.token-section-hint {
  margin: 0 2px 2px;
}
.token-service-row {
  padding: 14px 18px;
  border-radius: var(--radius-lg);
}
.token-service-row:hover {
  transform: none;
}
.token-service-header {
  gap: 12px;
}
.token-service-header.is-toggle {
  cursor: pointer;
  user-select: none;
}
/* Icon tile: the 16px lucide svg gets content-box padding, so no wrapper element is needed. */
.token-service-header .token-service-icon {
  box-sizing: content-box;
  padding: 9px;
  background: var(--accent-dim);
  border: 1px solid rgba(107, 159, 255, 0.2);
  border-radius: var(--radius-lg);
}
.token-service-info {
  min-width: 0;
}
.token-service-label {
  font-size: 15px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
/* Provider / description and the status pills share one meta line under the name. */
.token-service-meta {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 6px;
}
.token-service-sub {
  margin-top: 0;
}
.token-hint-badge,
.scope-badge {
  display: inline-flex;
  align-items: center;
  height: 20px;
  padding: 0 8px;
  border-radius: var(--radius-full);
  font-size: 11px;
  line-height: 1;
}
.tier-badge,
.window-badge {
  font-family: var(--font-sans);
  font-weight: 500;
}
.window-badge {
  color: var(--text-secondary);
  background: rgba(255, 255, 255, 0.05);
  border-color: var(--border-strong);
}
.system-default-row {
  opacity: 1;
  background: rgba(107, 159, 255, 0.06);
}
.system-badge {
  border-radius: var(--radius-full);
}

/* Header actions: test / delete / expand live on the summary row so a row can
   be tested or removed without opening its form. */
.token-header-actions {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-left: auto;
  flex-shrink: 0;
}
.token-header-actions .btn-sm {
  margin-right: 0;
  padding: 4px 10px;
}
.token-expand-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 28px;
  height: 28px;
  background: transparent;
  border: 1px solid var(--border-strong);
  border-radius: var(--radius-sm);
  color: var(--text-muted);
  cursor: pointer;
  transition: background var(--dur-fast), color var(--dur-fast);
}
.token-header-actions .token-expand-btn:hover {
  color: var(--text-primary);
  background: var(--bg-tertiary);
}
.token-expand-btn svg {
  transition: transform var(--dur-base) var(--ease-out);
}
.token-expand-btn svg.is-open {
  transform: rotate(180deg);
}
.token-service-row .token-edit-block {
  gap: 10px;
  padding-top: 14px;
  border-top: 1px solid var(--border);
}
.token-service-row .token-inline-msg {
  flex-shrink: 0;
}

/* ── Form controls ─────────────────────────────────────────────────────── */
.token-config-modal .input {
  height: 36px;
  padding: 6px 12px;
  font-size: 13px;
  border-radius: var(--radius-sm);
  background: rgba(0, 0, 0, 0.28);
}
.token-config-modal .input:focus {
  background: var(--bg-tertiary);
}
.token-service-row .token-url-input {
  font-size: 12px;
}
.token-service-row .token-url-hint {
  font-size: 11px;
  color: var(--text-muted);
}
.token-service-row .token-row-actions {
  margin-top: 4px;
}

/* ── Add model / add integration ───────────────────────────────────────── */
.token-add-section {
  padding: 4px 0 0;
  border-top: none;
}
/* Ghost "add" bar: full width but quiet, so the primary gradient stays on Save. */
.add-model-btn {
  width: 100%;
  justify-content: center;
  height: 42px;
  background: transparent;
  border: 1px dashed var(--border-strong);
  border-radius: var(--radius-md);
  color: var(--text-secondary);
  font-size: var(--text-md);
  font-weight: 500;
  box-shadow: none;
}
.add-model-btn:hover {
  background: var(--accent-dim);
  border-color: var(--accent);
  color: var(--text-primary);
  box-shadow: none;
}
/* Add forms: provider + model id (the two required choices) sit side by side;
   everything else spans the full width. */
.token-add-form {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 10px;
  padding: 14px;
  background: var(--bg-secondary);
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
}
.token-add-form > :nth-child(n + 3) {
  grid-column: 1 / -1;
}
.token-add-form--integrations > .input,
.token-add-form--integrations > .token-url-row {
  grid-column: 1 / -1;
}
.integration-picker {
  grid-column: 1 / -1;
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(200px, 1fr));
  gap: 8px;
}
.integration-option {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 10px 12px;
  text-align: left;
  background: var(--bg-tertiary);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  color: var(--text-secondary);
  cursor: pointer;
  transition: border-color var(--dur-base), background var(--dur-base);
}
.integration-option:hover {
  border-color: var(--border-strong);
  background: var(--bg-elevated);
}
.integration-option.selected {
  border-color: var(--accent);
  background: var(--accent-dim);
  box-shadow: var(--focus-ring);
}
.integration-option-icon {
  display: flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
  width: 34px;
  height: 34px;
  border-radius: var(--radius-md);
  background: rgba(255, 255, 255, 0.05);
  color: var(--accent);
  transition: background var(--dur-base), color var(--dur-base);
}
.integration-option.selected .integration-option-icon {
  background: var(--accent);
  color: #fff;
}
.integration-option-text {
  display: flex;
  flex-direction: column;
  min-width: 0;
}
.integration-option-name {
  font-size: var(--text-md);
  font-weight: 600;
  color: var(--text-primary);
}
.integration-option-desc {
  font-size: 11px;
  color: var(--text-muted);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

/* ── Empty state / sub-heading ─────────────────────────────────────────── */
.token-empty-state {
  padding: 28px 16px;
  border: 1px dashed var(--border-strong);
  border-radius: var(--radius-lg);
  font-size: var(--text-base);
  line-height: 1.5;
}
.token-section-title {
  padding: 0 2px;
  font-size: var(--text-sm);
  letter-spacing: 0.06em;
  text-transform: uppercase;
  color: var(--text-muted);
}

/* Transient flash after the context_exceeded button targets this row */
.token-service-row--highlight {
  border-left: 3px solid var(--accent);
  background: rgba(107, 159, 255, 0.08);
  transition: background 0.3s;
}
.system-badge {
  background: var(--accent);
  color: #fff;
  font-size: 11px;
  padding: 2px 6px;
  border-radius: 4px;
}
.btn-sm.danger {
  background: transparent;
  color: var(--color-error);
  border: 1px solid rgba(248, 113, 113, 0.35);
}
.btn-sm.danger:hover {
  background: rgba(248, 113, 113, 0.12);
  color: var(--color-error);
  box-shadow: none;
}
.token-url-mode-select {
  width: 120px;
  flex-shrink: 0;
  font-size: 12px;
}
.token-tier-select {
  width: 140px;
  flex-shrink: 0;
  font-size: 12px;
}
.tier-badge {
  border: none;
  background: rgba(127, 127, 127, 0.12);
}
.tier-badge.tier-low {
  background: rgba(16, 185, 129, 0.15);
  color: #34d399;
}
.tier-badge.tier-mid {
  background: rgba(245, 158, 11, 0.15);
  color: #fbbf24;
}
.tier-badge.tier-high {
  background: rgba(139, 92, 246, 0.15);
  color: #a78bfa;
}
.token-url-row {
  display: flex;
  gap: 8px;
}
.token-url-input {
  flex: 1;
}
.token-section-hint {
  margin: 0 2px 2px;
  font-size: 12px;
  color: var(--text-muted);
  line-height: 1.5;
}
.token-section-hint code {
  font-size: 11px;
  background: var(--bg-secondary, rgba(127, 127, 127, 0.15));
  padding: 1px 4px;
  border-radius: 3px;
}
.scope-badge.user-scope {
  background: rgba(59, 130, 246, 0.15);
  color: #60a5fa;
  white-space: nowrap;
}
.scope-badge.project-scope {
  background: rgba(16, 185, 129, 0.15);
  color: #34d399;
}
.mcp-section {
  /* Nested inside the integrations .token-section, which is the scrollable
     flex column of the tab. Inheriting its flex:1 would give this block
     flex-basis:0, and once enough integration rows push the panel past its
     max height the negative free space collapses the block to nothing.
     Keep content height here; the panel scrolls. */
  flex: 0 0 auto;
  overflow: visible;
  margin-top: 4px;
  padding-top: 12px;
}
.mcp-edit-block {
  margin: 4px 16px 8px;
}
.mcp-form-grid {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 8px;
  margin-bottom: 8px;
}
.mcp-toggle {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  color: var(--text-secondary);
}
.mcp-derived-hint {
  display: flex;
  flex-wrap: wrap;
  gap: 12px;
  margin: 0 0 8px;
  font-size: 12px;
  color: var(--text-secondary);
}
.mcp-inline-msg {
  margin: 6px 16px 0;
}
.token-section-title {
  display: flex;
  align-items: center;
  gap: 6px;
  font-weight: 600;
  color: var(--text-secondary);
}
.mcp-list {
  list-style: none;
  padding: 0;
  margin: 0;
}
.mcp-item {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 8px 16px;
  border-bottom: 1px solid var(--border);
}
.mcp-item:last-child {
  border-bottom: none;
}
.mcp-item-main {
  display: flex;
  align-items: center;
  gap: 8px;
}
.mcp-name {
  font-size: 13px;
  font-weight: 500;
}
.mcp-slug {
  font-size: 11px;
  color: var(--text-muted);
  font-family: var(--font-mono);
}
.mcp-item-meta {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.mcp-url {
  font-size: 11px;
  color: var(--text-muted);
  font-family: var(--font-mono);
  max-width: 220px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.mcp-status,
.mcp-auth {
  font-size: 10px;
  padding: 1px 6px;
  border-radius: 8px;
  white-space: nowrap;
}
.mcp-status.on {
  background: rgba(16, 185, 129, 0.15);
  color: #34d399;
}
.mcp-status.off {
  background: rgba(127, 127, 127, 0.15);
  color: var(--text-muted);
}
.mcp-auth.ok {
  background: rgba(16, 185, 129, 0.15);
  color: #34d399;
}
.mcp-auth.warn {
  background: rgba(245, 158, 11, 0.15);
  color: #fbbf24;
}
.mcp-secret-input {
  width: 200px;
  font-size: 11px;
  padding: 3px 6px;
}
</style>
