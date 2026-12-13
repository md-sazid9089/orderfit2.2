import { useRouter } from 'expo-router';
import { useRef, useState } from 'react';
import { View } from 'react-native';

import { Banner, Button, Card, CheckboxCard, Field, Heading, IconTile, QueryBoundary, Screen, SummaryRow, T } from '@/components/ui';
import { fonts } from '@/constants/theme';
import { ApiError, NetworkError, newIdempotencyKey } from '@/lib/api/client';
import { useBusinessId, useRequestLinkOtp, useRole, useSubscription, useVerifyExistingSubscription, useVerifyLinkOtp } from '@/lib/api/hooks';
import type { SubscriptionView } from '@/lib/api/applink';
import { asciiDigits } from '@/lib/format';
import { usePrefs, type StringKey } from '@/lib/i18n';
import { frequencyKey } from '@/lib/status';

// Plain next-step wording for each existing-subscription check outcome.
// Codes without an entry fall back to the server message.
const EXISTING_ERRORS: Record<string, StringKey> = {
  APPLINK_NOT_ACTIVE: 'existingNotActive',
  APPLINK_POSSESSION_REQUIRED: 'verifyExistingPossession',
  APPLINK_UNAVAILABLE: 'existingUnavailable',
  APPLINK_UNKNOWN: 'existingUnavailable',
  APPLINK_MALFORMED: 'existingUnreadable',
  APPLINK_REJECTED: 'existingRejected',
  APPLINK_IDENTITY_MISMATCH: 'existingMismatch',
  APPLINK_NUMBER_RESERVED: 'existingReserved',
  APPLINK_CHECK_COOLDOWN: 'existingWait',
  APPLINK_CHECK_RATE_LIMITED: 'existingWait',
  APPLINK_SIGNUP_PENDING: 'existingBusy',
  APPLINK_VERIFICATION_IN_PROGRESS: 'existingBusy',
};

export default function LinkNumber() {
  const { t } = usePrefs();
  const role = useRole();
  const business = useBusinessId();
  const subscription = useSubscription();
  return (
    <Screen title={t('linkTitle')} back>
      {role !== 'owner' ? <Banner tone="soft">{t('readOnly')}</Banner> : (
        <QueryBoundary q={subscription}>
          {(view) => <LinkNumberForm key={business} view={view} />}
        </QueryBoundary>
      )}
    </Screen>
  );
}

function LinkNumberForm({ view }: { view: SubscriptionView }) {
  const { t } = usePrefs();
  const router = useRouter();
  const req = useRequestLinkOtp();
  const ver = useVerifyLinkOtp();
  const existing = useVerifyExistingSubscription();
  const [msisdn, setMsisdn] = useState('');
  const [acceptedTerms, setAcceptedTerms] = useState<string | null>(null);
  const attemptKey = useRef<{ terms: string; key: string } | null>(null);
  const existingKey = useRef<{ phone: string; key: string } | null>(null);
  const verifyKey = useRef<{ attempt: string; otp: string; key: string } | null>(null);
  const [otp, setOtp] = useState('');
  const terms = view.signup_terms;
  const plan = terms?.plan;
  const amount = plan ? (plan.amount_bdt === 'TBD' ? t('priceTbd') : `৳${plan.amount_bdt}`) : '—';
  const consent = !!terms && acceptedTerms === terms.version;
  const attempt = view.otp_attempt;
  const phone = msisdn.replace(/\s/g, '');
  const canRequest = terms !== null && view.signup_available;
  const activationPending = view.state === 'REG_PENDING';
  const canStart = ['NOT_LINKED', 'UNREGISTERED', 'INITIAL'].includes(view.state);
  const error = ver.error ?? req.error;
  const phoneReady = /^(?:\+?880|0)1\d{9}$/.test(phone);

  return (
    <>
      <View style={{ alignItems: 'center', gap: 8 }}>
        <IconTile name="phone" size={52} />
        <Heading title={t('linkNumber')} subtitle={t('linkSub')} centered />
      </View>
      {activationPending || !canStart ? (
        <>
          {activationPending ? <Banner tone="soft">{t('activationPending')}</Banner> : null}
          <Button label={t('yourPlan')} onPress={() => router.replace('/plan')} />
        </>
      ) : attempt?.status === 'REQUESTING' ? (
        <Banner tone="soft">{t('otpRequestPending')}</Banner>
      ) : view.state === 'INITIAL' && !view.signup_available && !attempt ? (
        <Banner tone="soft">{t('signupInProgress')}</Banner>
      ) : !attempt ? (
        <>
          <Field label={t('phone')} value={msisdn} onChangeText={(value) => setMsisdn(asciiDigits(value))} keyboardType="phone-pad" autoComplete="tel" placeholder="01XXXXXXXXX" />
          <Card tone="soft">
            <T style={{ fontFamily: fonts.textBold }}>{t('verifyExistingTitle')}</T>
            <T>{t('existingStep1')}</T>
            <T>{t('existingStep2')}</T>
            <T>{t('existingStep3')}</T>
            <T>{t('verifyExistingBody')} {t('verifyExistingPrice')}</T>
          </Card>
          <Button label={t('verifyExistingAction')} busy={existing.isPending} disabled={!phoneReady} onPress={() => {
            if (existingKey.current?.phone !== phone) existingKey.current = { phone, key: newIdempotencyKey() };
            existing.mutate({ msisdn: phone, key: existingKey.current.key }, {
              onError: (err) => { if (!(err instanceof NetworkError)) existingKey.current = null; },
              onSuccess: () => { existingKey.current = null; router.replace('/plan'); },
            });
          }} />
          {existing.error ? (
            <Banner tone="bad">
              {existing.error instanceof ApiError
                ? (EXISTING_ERRORS[existing.error.code] ? t(EXISTING_ERRORS[existing.error.code]) : existing.error.message)
                : t('errorGeneric')}
            </Banner>
          ) : null}
          <T style={{ fontFamily: fonts.textBold, marginTop: 8 }}>{t('newSubscriptionTitle')}</T>
          <Card tone="soft" style={{ padding: 0, overflow: 'hidden', borderRadius: 14 }}>
            <T style={{ padding: 14, paddingBottom: 6, fontFamily: fonts.textBold }}>{t('consentTitle')}</T>
            <SummaryRow label={t('planName')} value={plan?.name ?? '—'} />
            <SummaryRow label={t('planAmount')} value={amount} />
            <SummaryRow label={t('planFrequency')} value={plan ? (frequencyKey(plan.frequency) ? t(frequencyKey(plan.frequency) as StringKey) : plan.frequency) : '—'} last />
          </Card>
          {!canRequest ? <Banner tone="soft">{t('paymentUnavailable')}</Banner> : null}
          {canRequest ? <CheckboxCard checked={consent} onPress={() => setAcceptedTerms(consent ? null : terms.version)} title={terms.consent_text} /> : null}
          <Button label={t('getOtp')} busy={req.isPending} disabled={!consent || !phoneReady || !canRequest} onPress={() => {
            if (!terms) return;
            const input = JSON.stringify([phone, terms.version]);
            if (attemptKey.current?.terms !== input) attemptKey.current = { terms: input, key: newIdempotencyKey() };
            req.mutate({ msisdn: phone, termsVersion: terms.version, key: attemptKey.current.key }, {
              onError: (err) => { if (!(err instanceof NetworkError)) attemptKey.current = null; },
              onSuccess: () => { attemptKey.current = null; setAcceptedTerms(null); setOtp(''); },
            });
          }} />
        </>
      ) : (
        <>
          <Banner tone="good">{t('otpSent')}</Banner>
          <Field label={t('enterOtp')} value={otp} keyboardType="number-pad" autoComplete="one-time-code"
            onChangeText={(value) => setOtp(asciiDigits(value).replace(/[^0-9]/g, '').slice(0, 10))} />
          {!view.signup_available ? <Banner tone="soft">{t('paymentUnavailable')}</Banner> : null}
          <Button label={t('confirmOtp')} busy={ver.isPending} disabled={!view.signup_available || !/^[0-9]{4,10}$/.test(otp)} onPress={() => {
            if (verifyKey.current?.attempt !== attempt.attempt_id || verifyKey.current.otp !== otp) {
              verifyKey.current = { attempt: attempt.attempt_id, otp, key: newIdempotencyKey() };
            }
            ver.mutate({ attemptId: attempt.attempt_id, otp, key: verifyKey.current.key }, {
              onSuccess: () => { verifyKey.current = null; setOtp(''); router.replace('/plan'); },
              onError: (err) => {
                if (err instanceof ApiError && err.status < 500) {
                  verifyKey.current = null;
                  setOtp('');
                }
              },
            });
          }} />
        </>
      )}
      {error ? (
        <Banner tone="bad">
          {error instanceof ApiError && error.code === 'APPLINK_POSSESSION_REQUIRED'
            ? t('verifyExistingPossession')
            : error instanceof ApiError
              ? error.message
              : t('errorGeneric')}
        </Banner>
      ) : null}
    </>
  );
}
