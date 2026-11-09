export const ONBOARDING_STEPS = [
  'STEP_1_DAEMON_CHECK',
  'STEP_2_WORKSPACE_BIND',
  'STEP_3_KEYCHAIN_SECRET',
  'STEP_4_DOCTOR_SELF_CHECK',
  'READY',
];

export function evaluateOnboardingState({ daemonAlive, workspaceBound, credentialsConfigured, doctorPassed }) {
  if (!daemonAlive) return { currentStep: 'STEP_1_DAEMON_CHECK', stepIndex: 0, ready: false };
  if (!workspaceBound) return { currentStep: 'STEP_2_WORKSPACE_BIND', stepIndex: 1, ready: false };
  if (!credentialsConfigured) return { currentStep: 'STEP_3_KEYCHAIN_SECRET', stepIndex: 2, ready: false };
  if (!doctorPassed) return { currentStep: 'STEP_4_DOCTOR_SELF_CHECK', stepIndex: 3, ready: false };
  return { currentStep: 'READY', stepIndex: 4, ready: true };
}

export function validateKeychainSecretInput({ provider, secretRef, secretValue }) {
  if (!['openai', 'openai_compatible', 'anthropic', 'gemini', 'ollama', 'feishu'].includes(provider)) {
    throw Error('UNSUPPORTED_PROVIDER');
  }
  const legacyPrefix = provider === 'feishu' ? 'keychain:feishu:' : `keychain:provider:${provider}:`;
  const gaPrefix =
    provider === 'feishu' ? 'channel:feishu:' : `model:${provider === 'openai' ? 'openai_compatible' : provider}:`;
  if (
    typeof secretRef !== 'string' ||
    !(secretRef.startsWith(legacyPrefix) || secretRef.startsWith(gaPrefix) || secretRef.startsWith(`model:${provider}:`))
  ) {
    throw Error('INVALID_KEYCHAIN_COMPARTMENT_REF');
  }
  if (typeof secretValue !== 'string' || secretValue.trim().length < 6) {
    throw Error('EMPTY_OR_SHORT_SECRET');
  }
  return {
    provider,
    secretRef,
    persistInWebViewDomOrLocalStorage: false,
    redactedPreview: `${secretRef} (••••${secretValue.slice(-4)})`,
  };
}

export const GA_ONBOARDING_STEPS = [
  'STEP_1_PLATFORM_CHECK',
  'STEP_2_EXTERNAL_RUNTIME',
  'STEP_3_BROWSER_MODE',
  'STEP_4_OWNER_WORKSPACE',
  'STEP_5_KEYCHAIN_SECRET',
  'STEP_6_SAFETY_DRILL',
  'READY',
];

export function evaluateGaOnboardingReadiness({
  os = 'Darwin',
  arch = 'arm64',
  macosMajor = 15,
  externalRuntimeReady = false,
  bundledPythonInApp = false,
  networkDownloadRequired = false,
  networkDownloadConsented = false,
  networkOffline = false,
  browserMode = 'managed_chromium',
  managedChromiumReady = false,
  systemChromeCompatible = false,
  daemonAlive = false,
  workspaceBound = false,
  credentialsConfigured = false,
  safetyDrillCompleted = false,
} = {}) {
  if (os !== 'Darwin' || arch !== 'arm64' || Number(macosMajor) < 15) {
    return {
      currentStep: 'STEP_1_PLATFORM_CHECK',
      stepIndex: 0,
      ready: false,
      blockerCode: 'UNSUPPORTED_PLATFORM_REQUIRES_MACOS15_ARM64',
      retryable: false,
    };
  }
  if (bundledPythonInApp) {
    return {
      currentStep: 'STEP_2_EXTERNAL_RUNTIME',
      stepIndex: 1,
      ready: false,
      blockerCode: 'BUNDLED_PYTHON_IN_APP_FORBIDDEN',
      retryable: false,
    };
  }
  if (!externalRuntimeReady) {
    if (networkDownloadRequired && !networkDownloadConsented) {
      return {
        currentStep: 'STEP_2_EXTERNAL_RUNTIME',
        stepIndex: 1,
        ready: false,
        blockerCode: 'NETWORK_DOWNLOAD_CONSENT_REQUIRED',
        retryable: true,
      };
    }
    if (networkOffline) {
      return {
        currentStep: 'STEP_2_EXTERNAL_RUNTIME',
        stepIndex: 1,
        ready: false,
        blockerCode: 'NETWORK_OFFLINE_RETRY_AVAILABLE',
        retryable: true,
      };
    }
    return {
      currentStep: 'STEP_2_EXTERNAL_RUNTIME',
      stepIndex: 1,
      ready: false,
      blockerCode: 'EXTERNAL_RUNTIME_MISSING',
      retryable: true,
    };
  }
  if (!['managed_chromium', 'system_chrome'].includes(browserMode)) {
    return {
      currentStep: 'STEP_3_BROWSER_MODE',
      stepIndex: 2,
      ready: false,
      blockerCode: 'INVALID_BROWSER_MODE',
      retryable: true,
    };
  }
  if (browserMode === 'managed_chromium' && !managedChromiumReady) {
    return {
      currentStep: 'STEP_3_BROWSER_MODE',
      stepIndex: 2,
      ready: false,
      blockerCode: 'MANAGED_CHROMIUM_NOT_READY',
      silentFallbackPermitted: false,
      retryable: true,
    };
  }
  if (browserMode === 'system_chrome' && !systemChromeCompatible) {
    return {
      currentStep: 'STEP_3_BROWSER_MODE',
      stepIndex: 2,
      ready: false,
      blockerCode: 'SYSTEM_CHROME_MISSING_OR_INCOMPATIBLE',
      silentFallbackPermitted: false,
      retryable: true,
    };
  }
  if (!daemonAlive || !workspaceBound) {
    return {
      currentStep: 'STEP_4_OWNER_WORKSPACE',
      stepIndex: 3,
      ready: false,
      blockerCode: 'DAEMON_OR_WORKSPACE_NOT_BOUND',
      retryable: true,
    };
  }
  if (!credentialsConfigured) {
    return {
      currentStep: 'STEP_5_KEYCHAIN_SECRET',
      stepIndex: 4,
      ready: false,
      blockerCode: 'KEYCHAIN_SECRET_MISSING',
      retryable: true,
    };
  }
  if (!safetyDrillCompleted) {
    return {
      currentStep: 'STEP_6_SAFETY_DRILL',
      stepIndex: 5,
      ready: false,
      blockerCode: 'SAFETY_DRILL_PENDING',
      retryable: true,
    };
  }
  return {
    currentStep: 'READY',
    stepIndex: 6,
    ready: true,
    blockerCode: null,
    silentFallbackPermitted: false,
    retryable: false,
  };
}
