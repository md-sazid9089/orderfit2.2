import { ConfirmedOrderAsk } from '@/components/ConfirmedOrderAsk';
import { ConfirmedOrderFit } from '@/components/ConfirmedOrderFit';
import { useRouter } from 'expo-router';
import { useEffect, useRef, useState } from 'react';
import { Pressable, View } from 'react-native';

import { CurrencyPicker, RateInfo } from './CurrencyFields';
import { orderCosting, type PackagingEstimate } from '@/lib/order-costing';
import { Packaging } from './Packaging';
import { normalizeEntry, type Currency } from '@/lib/currency';
import { useRates } from '@/lib/use-rates';
import { CompactAction, FactGrid, LedgerRow, ValuePanel } from '@/components/FinancialSummary';
import { costedSupplierId, explicitDraftFromOrder, minorToTakaInput, OrderTermsFields, orderTermsPayload, orderCostLabel, takaToMinor, validDate, withCostedSupplier, type OrderTermsDraft } from '@/components/OrderTermsFields';
import { ResultChart } from '@/components/CashResult';
import { ResultSummary } from '@/components/ResultSummary';
import { Banner, Button, Card, Field, Heading, List, Pill, QueryBoundary, Row, Screen, Sheet, SummaryRow, T } from '@/components/ui';
import { fonts } from '@/constants/theme';
import { ApiError, newIdempotencyKey } from '@/lib/api/client';
import {
  canApprove,
  canWrite,
  useAcceptOrder,
  useBusinessId,
  useConfirmOrderInputs,
  useEvaluateOrder,
  useMobileEvaluation,
  useMobileCheques,
  useMobileOperation,
  useMobileOrderBundles,
  useOrderObligations,
  useMobileSeries,
  useOrderCancellations,
  useOrderCoverageRequirement,
  useOrderOperations,
  useRecordOrderCancellation,
  useCorrectOrderCancellation,
  useReopenStandaloneOrder,
  useResumeMobileOperation,
  useRole,
  useStandaloneOrderReview,
  useUpdateOrder,
} from '@/lib/api/hooks';
import { isBundleUnavailableForApproval } from '@/lib/api/sandbox-execution';
import { CustomerPicker } from '@/components/CustomerPicker';
import { clearOrderCommand, getPendingOrderCommand, prepareOrderCommand, type PendingOrderCommand } from '@/lib/api/order-command-store';
import type { MobileEvaluateOrderRequest, MobileOrderView, MobileReopenOrder, MobileUpdateOrder } from '@/lib/api/orderfit';
import { useSession } from '@/lib/auth/session';
import { asciiDigits, formatDay, formatMoney } from '@/lib/format';
import { usePrefs } from '@/lib/i18n';
import type { SavedProposal } from '@/components/decision/DecisionState';

function isTerminalClientError(error: unknown): boolean {
  return (
    error instanceof ApiError &&
    error.status >= 400 &&
    error.status < 500 &&
    error.status !== 408 &&
    error.status !== 429
  );
}

/** The single dated supplier payable apparel costing describes (legacy or explicit). */
function costedSupplier(o: MobileOrderView): { amount_minor: string | null; date: string } | null {
  if (o.costs) {
    const lines = o.costs.filter((line) => line.kind === 'supplier_payment');
    return lines.length === 1 ? { amount_minor: lines[0].amount_minor ?? null, date: lines[0].date } : null;
  }
  return o.supplier_cost ? { amount_minor: o.supplier_cost.amount_minor, date: o.supplier_cost.event_date } : null;
}

type EditDraft = {
  packaging: PackagingEstimate | null;
  orderCurrency: Currency;
  costCurrency: Currency;
  fabric: string;
  quantity: string;
  ref: string;
  customerId: string;
  customerName: string;
  orderValueTaka: string;
  terms: OrderTermsDraft;
  version: number;
  orderDate: string;
  deliveryDate: string;
  costTaka: string;
  costDate: string;
};

type RecoverableWrite =
  | { operation: 'update_order'; body: MobileUpdateOrder }
  | { operation: 'reopen_order'; body: MobileReopenOrder };

type PendingWrite = RecoverableWrite & PendingOrderCommand;

function draftFromOrder(o: MobileOrderView): EditDraft {
  const supplierCost = costedSupplier(o);
  const supplierMinor = supplierCost?.amount_minor ?? null;
  return {
    ref: o.public_ref,
    packaging: o.costing?.packaging && supplierMinor ? {
      items:o.costing.packaging.items, amount_minor:(BigInt(supplierMinor)-BigInt(o.costing.packaging.other_supplier_minor)).toString(),
    } : null,
    orderCurrency: o.costing?.revenue_fx?.currency ?? 'BDT',
    costCurrency: o.costing?.cost_fx?.currency ?? 'BDT',
    quantity: o.costing?.quantity ? String(o.costing.quantity) : '',
    fabric: o.costing?.fabric_minor ? minorToTakaInput(o.costing.fabric_minor) : '',
    customerId: o.customer_id,
    customerName: o.customer_name ?? '',
    orderValueTaka: minorToTakaInput(o.costing?.revenue_fx?.original_minor ?? o.order_value_minor),
    terms: explicitDraftFromOrder(o),
    version: o.version,
    orderDate: o.order_date,
    deliveryDate: o.delivery_date,
    costTaka: o.costing?.packaging?.other_supplier_minor === '0' ? '' : supplierMinor ? minorToTakaInput(o.costing?.cost_fx?.original_minor ?? o.costing?.packaging?.other_supplier_minor ?? supplierMinor) : '',
    costDate: supplierCost?.date ?? '',
  };
}

export function StandaloneOrderDraft({ id, askFirst = false, proposal }: {
  id: string;
  askFirst?: boolean;
  proposal?: SavedProposal;
}) {
  const { t, lang, colors } = usePrefs();
  const router = useRouter();
  const { state: sessionState } = useSession();
  const userScope = sessionState.status === 'signed-in' ? sessionState.userId : '';
  const businessId = useBusinessId();
  const review = useStandaloneOrderReview(id);
  const reviewable = review.data?.order.status !== 'accepted';
  const coverage = useOrderCoverageRequirement(
    id, reviewable ? review.data?.input_version : undefined, review.data?.financial_revision,
  );
  const orderBundles = useMobileOrderBundles(id);
  const confirm = useConfirmOrderInputs(id);
  const evaluate = useEvaluateOrder(id);
  const accept = useAcceptOrder(id);
  const recordCancellation = useRecordOrderCancellation(id);
  const correctCancellation = useCorrectOrderCancellation(id);
  const orderCancellations = useOrderCancellations(id, review.data?.order.status === 'accepted');
  const updateOrder = useUpdateOrder(id);
  const reopenOrder = useReopenStandaloneOrder(id);
  const orderOps = useOrderOperations(id);
  const {
    mutate: resumeOperation,
    isPending: isResuming,
    error: resumeError,
    variables: resumeId,
    submittedAt: resumeSubmittedAt,
  } = useResumeMobileOperation(id);
  const [editing, setEditing] = useState(false);
  const [editDraft, setEditDraft] = useState<EditDraft | null>(null);
  const proposalOpened = useRef(false);
  const proposalReview = review.data;
  useEffect(() => {
    if (!proposal || !proposalReview || proposalOpened.current ||
      proposalReview.is_stale || proposal.evaluationId !== proposalReview.order.live_evaluation_id ||
      !canWrite(sessionState.status === 'signed-in' ? sessionState.role : 'viewer')) return;
    proposalOpened.current = true;
    const initial = draftFromOrder(proposalReview.order);
    setEditDraft({ ...initial, terms: { ...initial.terms, mode: proposal.bps == null ? 'amount' : 'bps',
      advance: proposal.bps == null ? minorToTakaInput(proposal.advanceMinor) : String(proposal.bps),
      advanceDate: proposal.advanceDate, remainingDate: proposal.remainingDate } });
    setEditing(true);
  }, [proposal, proposalReview, sessionState]);
  const rates = useRates(!!editDraft && (editDraft.orderCurrency !== "BDT" || editDraft.costCurrency !== "BDT"));
  const [writeRecovery, setWriteRecovery] = useState<{ scope: string; commands: PendingWrite[] }>();
  const [writeError, setWriteError] = useState<'storage' | 'retry' | 'conflict' | null>(null);
  const [recoveredWrite, setRecoveredWrite] = useState(false);
  const [sendingWrite, setSendingWrite] = useState(false);
  const writeInFlight = useRef(false);
  const commandScope = `${userScope}:${businessId}:${id}`;
  const mountedCommandScope = useRef<string | null>(null);
  const storedWrites = writeRecovery?.scope === commandScope ? writeRecovery.commands : undefined;
  const nextStoredWrite = storedWrites?.[0];
  const [acceptEvaluationId, setAcceptEvaluationId] = useState<string | null>(null);
  const acceptanceKey = useRef<{ businessId: string; evaluationId: string; key: string } | null>(null);
  const [cancelSheetOpen, setCancelSheetOpen] = useState(false);
  const cheques = useMobileCheques(cancelSheetOpen);
  const obligations = useOrderObligations(id, cancelSheetOpen);
  const obligationItems = obligations.data?.pages.flatMap((page) => page.items) ?? [];
  const [correctingCancellationId, setCorrectingCancellationId] = useState<string | null>(null);
  const [cancelDate, setCancelDate] = useState(() => new Date().toISOString().slice(0, 10));
  const [cancelEvidence, setCancelEvidence] = useState('');
  const [cancelReason, setCancelReason] = useState('');
  const [costChoices, setCostChoices] = useState<Record<string, 'committed' | 'avoided'>>({});
  const [cancelFlowKind, setCancelFlowKind] = useState<
    'advance_refund' | 'customer_compensation' | 'supplier_cancellation_charge' | 'salvage_proceeds'
  >('advance_refund');
  const [cancelFlowAmount, setCancelFlowAmount] = useState('');
  const [cancelFlowDate, setCancelFlowDate] = useState(() => new Date().toISOString().slice(0, 10));
  const [cancelFlows, setCancelFlows] = useState<
    {
      kind: 'advance_refund' | 'customer_compensation' | 'supplier_cancellation_charge' | 'salvage_proceeds';
      amount_minor: string;
      effective_date: string;
      certainty: 'confirmed' | 'expected';
      note?: string | null;
    }[]
  >([]);
  const cancelKey = useRef<{ businessId: string; orderId: string; digest: string; key: string } | null>(null);
  const role = useRole();
  const [acknowledged, setAcknowledged] = useState<string | null>(null);
  const [selectedOption, setSelectedOption] = useState<string>('accept_as_is');
  const [pendingOpId, setPendingOpId] = useState<string | null>(null);
  const discoveredActiveOp = orderOps.data?.find(
    (op) =>
      (op.status === 'pending' || op.status === 'running') &&
      op.snapshot_id === review.data?.confirmed_snapshot?.snapshot_id,
  );
  const effectivePendingOpId = pendingOpId ?? discoveredActiveOp?.operation_id ?? null;
  const pendingOp = useMobileOperation(effectivePendingOpId);
  const activeOperation = pendingOp.data ??
    (discoveredActiveOp?.operation_id === effectivePendingOpId ? discoveredActiveOp : undefined);
  const resumeOperationId = activeOperation?.operation_id;
  const operationStatus = activeOperation?.status;
  const operationLease = activeOperation?.lease_expires_at;
  const writable = canWrite(role);

  const evalId = review.data?.confirmed_snapshot ? review.data.latest_evaluation_id : null;
  const evaluation = useMobileEvaluation(evalId);
  const isPollingOp =
    !!effectivePendingOpId &&
    pendingOp.data?.status !== 'succeeded' &&
    pendingOp.data?.status !== 'failed';

  useEffect(() => {
    if (
      !writable ||
      !resumeOperationId ||
      isResuming ||
      (operationStatus !== 'pending' && operationStatus !== 'running') ||
      (resumeId === resumeOperationId && isTerminalClientError(resumeError))
    ) return;

    // A running operation may still belong to another request. Use the latest
    // server lease and pace retries when a response is lost or the clock differs.
    const leaseEnd = operationStatus === 'running' && operationLease ? Date.parse(operationLease) : 0;
    const retryDelay = resumeError && resumeId === resumeOperationId ? 5000 : 1000;
    const timer = setTimeout(
      () => resumeOperation(resumeOperationId),
      Math.min(30_000, Math.max(retryDelay, (leaseEnd || 0) - Date.now())),
    );
    return () => clearTimeout(timer);
  }, [
    isResuming, operationLease, operationStatus, resumeError, resumeId,
    resumeOperation, resumeOperationId, resumeSubmittedAt, writable,
  ]);

  const { refetch: refetchReview } = review;
  const completedEvaluationOperation = pendingOp.data?.status === 'succeeded' ? pendingOp.data.operation_id : null;
  useEffect(() => {
    if (completedEvaluationOperation) void refetchReview();
  }, [completedEvaluationOperation, refetchReview]);
  const activeOptionKey =
    evaluation.data &&
    (selectedOption === 'accept_as_is' ||
      evaluation.data.counter_terms.some((c) => c.option_key === selectedOption))
      ? selectedOption
      : 'accept_as_is';
  const series = useMobileSeries(evalId, activeOptionKey, 'base');

  useEffect(() => {
    mountedCommandScope.current = commandScope;
    let active = true;
    void Promise.all([
      getPendingOrderCommand<MobileUpdateOrder>(userScope, businessId, id, 'update_order'),
      getPendingOrderCommand<MobileReopenOrder>(userScope, businessId, id, 'reopen_order'),
    ]).then(([update, reopen]) => {
      if (!active) return;
      const commands: PendingWrite[] = [];
      if (update) commands.push({ ...update, operation: 'update_order' });
      if (reopen) commands.push({ ...reopen, operation: 'reopen_order' });
      setWriteRecovery({ scope: commandScope, commands: commands.sort((a, b) => a.createdAt.localeCompare(b.createdAt)) });
    }).catch(() => {
      if (active) setWriteError('storage');
    });
    return () => {
      active = false;
      mountedCommandScope.current = null;
    };
  }, [businessId, commandScope, id, userScope]);

  function handleCommandStorageError() {
    if (mountedCommandScope.current === commandScope) setWriteError('storage');
  }

  async function sendWrite(write: RecoverableWrite, previous?: PendingWrite) {
    if (!storedWrites || (!previous && nextStoredWrite) || writeInFlight.current || !writable || !userScope) return;
    writeInFlight.current = true;
    setSendingWrite(true);
    setWriteError(null);
    setRecoveredWrite(false);
    try {
      const prepared = previous ?? await prepareOrderCommand({
        userScope,
        businessId,
        orderId: id,
        operation: write.operation,
        expectedVersion: write.body.expected_version,
        body: write.body,
      });
      const command = previous ?? { ...prepared, ...write };
      if (mountedCommandScope.current !== commandScope) return;
      const key = command.key;
      const commands = previous ? storedWrites : [command];
      setWriteRecovery({ scope: commandScope, commands });
      try {
        if (command.operation === 'update_order') {
          await updateOrder.mutateAsync({ key, body: command.body });
        } else {
          await reopenOrder.mutateAsync({ key, body: command.body });
        }
      } catch (error) {
        if (mountedCommandScope.current !== commandScope) return;
        if (!(error instanceof ApiError) || ![400, 409, 422].includes(error.status)) {
          setWriteError('retry');
          return;
        }
        await clearOrderCommand(userScope, businessId, id, command.operation, command.key);
        if (mountedCommandScope.current === commandScope) {
          setWriteRecovery({ scope: commandScope, commands: commands.filter((entry) => entry.key !== key) });
          setWriteError(error.status === 409 ? 'conflict' : 'retry');
          if (error.status === 409) {
            setEditing(false);
            setEditDraft(null);
          }
        }
        return;
      }
      await clearOrderCommand(userScope, businessId, id, command.operation, command.key);
      if (mountedCommandScope.current !== commandScope) return;
      setWriteRecovery({ scope: commandScope, commands: commands.filter((entry) => entry.key !== key) });
      setRecoveredWrite(Boolean(previous));
      setEditing(false);
      setEditDraft(null);
      setAcknowledged(null);
      setPendingOpId(null);
      setAcceptEvaluationId(null);
    } catch {
      handleCommandStorageError();
    } finally {
      writeInFlight.current = false;
      if (mountedCommandScope.current === commandScope) setSendingWrite(false);
    }
  }

  return (
    <Screen title={askFirst ? t('askOrderFit') : t('reviewInputs')} back>
      <QueryBoundary q={review}>
        {(r) => {
          const o = r.order;
          const hash = r.snapshot_hash;
          const warnings = r.findings.filter((f) => !f.blocking);
          const blocked = r.findings.some((f) => f.blocking);
          const accepted = o.status === 'accepted' || accept.data?.order_id === id;
          const isConfirmed = r.confirmed_snapshot !== null;
          const askPanel = !accepted && r.confirmed_snapshot && writable && o.payment_terms && !editing && !r.is_stale && storedWrites && !nextStoredWrite ? (
            <ConfirmedOrderAsk
              key={`${commandScope}:${role}:${r.confirmed_snapshot.snapshot_id}:${r.input_version}:${r.financial_revision}:${r.forecast_reference_date}`}
              businessId={businessId} review={r} initiallyOpen={askFirst} onRefresh={() => void review.refetch()}
            />
          ) : null;

          if (askFirst) {
            return (
              <>
                <ValuePanel label={t('orderValue')} value={formatMoney(o.order_value_minor, o.currency)}
                  icon="receipt" context={[o.public_ref, o.customer_name].filter(Boolean).join(' · ')}
                  badge={<Pill tone={accepted || isConfirmed ? 'good' : 'neutral'}>{t(accepted ? 'orderAccepted' : isConfirmed ? 'orderConfirmed' : 'orderDraft')}</Pill>}
                />
                {askPanel ?? <Banner tone="soft">{lang === 'bn'
                  ? 'প্রশ্ন করতে সম্পাদনার অনুমতি ও নিশ্চিত, হালনাগাদ শর্তসহ একটি খোলা অর্ডার লাগবে। অসমাপ্ত পরিবর্তন থাকলে আগে শেষ করুন।'
                  : 'Ask requires edit access and an open order with current, confirmed payment terms. Finish any pending changes first.'}</Banner>}
                <Button variant="outline" label={t('reviewInputs')} onPress={() => router.setParams({ focus: '' })} />
              </>
            );
          }

          return (
            <>
              <ValuePanel label={t('orderValue')} value={formatMoney(o.order_value_minor, o.currency)}
                icon="receipt" context={[o.public_ref, o.customer_name].filter(Boolean).join(' · ')}
                badge={<Pill tone={accepted || isConfirmed ? 'good' : 'neutral'}>{t(accepted ? 'orderAccepted' : isConfirmed ? 'orderConfirmed' : 'orderDraft')}</Pill>}
              />

              <View style={{ flexDirection: 'row', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: 6 }}>
                <Heading title={t('orderTerms')} />
                {writable && !accepted && storedWrites && !nextStoredWrite ? (
                  <View style={{ flexDirection: 'row', flexWrap: 'wrap', gap: 8 }}>
                    <CompactAction
                      label={editing ? t('cancel') : t('editOrder')}
                      onPress={() => {
                        updateOrder.reset();
                        reopenOrder.reset();
                        if (editing) {
                          setEditing(false);
                          setEditDraft(null);
                        } else {
                          setEditDraft(draftFromOrder(o));
                          setEditing(true);
                        }
                      }}
                    />
                    {isConfirmed && !editing ? (
                      <Button
                        variant="outline"
                        label={t('reopenOrder')}
                        busy={sendingWrite}
                        onPress={() => void sendWrite({
                          operation: 'reopen_order',
                          body: { expected_version: r.version },
                        })}
                      />
                    ) : null}
                  </View>
                ) : null}
              </View>
              <FactGrid items={[
                { label: t('dateOrder'), value: formatDay(o.order_date, lang, true) },
                { label: t('deliveryDate'), value: formatDay(o.delivery_date, lang, true) },
                ...(o.payment_terms ? [
                  {
                    label: lang === 'bn' ? '\u0985\u0997\u09cd\u09b0\u09bf\u09ae' : 'Advance',
                    value: o.payment_terms.advance_bps != null ? (o.payment_terms.advance_bps / 100) + '%'
                      : formatMoney(o.payment_terms.advance_amount_minor ?? '0', 'BDT'),
                    note: o.payment_terms.advance_date ? formatDay(o.payment_terms.advance_date, lang, true) : undefined,
                  },
                  {
                    label: t('dueDate'),
                    value: o.payment_terms.remaining_date ? formatDay(o.payment_terms.remaining_date, lang, true) : '\u2014',
                  },
                  ...(o.costs ?? []).map((line) => ({
                    label: orderCostLabel(line.kind, lang),
                    value: line.amount_minor == null ? t('missing') : formatMoney(line.amount_minor, 'BDT'),
                    note: formatDay(line.date, lang, true),
                  })),
                ] : [
                  { label: t('paymentDay'), value: String(o.payment_days) + ' ' + t('day'), note: t('paymentAnchor') },
                  ...(o.supplier_cost ? [{ label: t('costAmount'), value: formatMoney(o.supplier_cost.amount_minor, o.currency), note: formatDay(o.supplier_cost.event_date, lang, true) }] : []),
                ]),
              ]} />

              {o.costing && <Card>
                {o.costing.packaging?.items.map(item=><T key={item.name}>{item.name} · {item.units} × {formatMoney(item.unit_minor,'BDT')}</T>)}
                {o.costing.quantity && <T>Order quantity · {o.costing.quantity} pieces</T>}
                {o.costing.fabric_minor && <T>Fabric included · {formatMoney(o.costing.fabric_minor, 'BDT')}</T>}
                {([['Buyer', o.costing.revenue_fx], ['Supplier', o.costing.cost_fx]] as const).map(([label, fx]) =>
                  fx && <T key={label}>{label} · {minorToTakaInput(fx.original_minor)} {fx.currency} · 1 BDT = {fx.units_per_bdt} {fx.currency} · {new Date(fx.updated_at).toLocaleString()}</T>)}
              </Card>}
              {writable && writeError ? (
                <Banner tone={writeError === 'conflict' ? 'warn' : 'bad'}>
                  {t(writeError === 'storage' ? 'orderCommandStorageError' : writeError === 'conflict' ? 'conflict' : 'errorGeneric')}
                </Banner>
              ) : null}

              {writable && recoveredWrite ? <Banner tone="good">{t('recoveredOrderWrite')}</Banner> : null}

              {writable && nextStoredWrite ? (
                <Card style={{ gap: 8 }}>
                  <T>{t('recoverOrderWrite')}</T>
                  <Button
                    variant="outline"
                    label={t(nextStoredWrite.operation === 'update_order' ? 'retryOrderEdit' : 'retryOrderReopen')}
                    busy={sendingWrite}
                    onPress={() => void sendWrite(nextStoredWrite, nextStoredWrite)}
                  />
                </Card>
              ) : null}

              {editing && editDraft && writable && !accepted && !nextStoredWrite ? (() => {
                const setField = (k: Exclude<keyof EditDraft, 'terms' | 'version'>) => (v: string) =>
                  setEditDraft((prev) => (prev ? { ...prev, [k]: v } : prev));
                const setNum = (k: Exclude<keyof EditDraft, 'terms' | 'version'>) => (v: string) => setField(k)(asciiDigits(v));
                const setTerms = (terms: OrderTermsDraft) =>
                  setEditDraft((prev) => prev ? { ...prev, terms } : prev);
                const ref = editDraft.ref.trim();
                const revenue = normalizeEntry(editDraft.orderValueTaka, editDraft.orderCurrency, rates.data, o.costing?.revenue_fx);
                // Apparel costing edits the order's only supplier payment line; with several
                // supplier lines, those lines are edited in OrderTermsFields instead.
                const supplierId = costedSupplierId(editDraft.terms);
                const supplier = supplierId ? normalizeEntry(editDraft.costTaka, editDraft.costCurrency, rates.data, o.costing?.cost_fx) : null;
                const packaging = supplierId ? editDraft.packaging : null;
                const orderMinor = revenue?.minor;
                const {costMinor, valid:costingValid, costing} = orderCosting(revenue,supplier,supplierId ? editDraft.fabric : '',editDraft.quantity,packaging);
                const zeroSupplier = !packaging && takaToMinor(editDraft.costTaka) === '0';
                const explicit = orderTermsPayload(
                  withCostedSupplier(editDraft.terms, supplierId, editDraft.costDate, editDraft.costTaka, costMinor, !!packaging),
                  editDraft.orderDate,
                );
                const staleEdit = editDraft.version !== r.version;
                const canSubmitEdit = costingValid && !staleEdit && !!ref &&
                  (!supplierId || !editDraft.costTaka || !!supplier || zeroSupplier) &&
                  !/[\u0000-\u001f\u007f]/.test(ref) &&
                  !!editDraft.customerId && !!orderMinor &&
                  validDate(editDraft.orderDate) &&
                  validDate(editDraft.deliveryDate) &&
                  editDraft.deliveryDate >= editDraft.orderDate &&
                  !!explicit && !sendingWrite;

                return (
                  <Card style={{ gap: 10 }}>
                    <T style={{ color: colors.accentInk, fontFamily: fonts.textBold }}>{t('editOrder')}</T>
                    {staleEdit ? <Banner tone="warn">{t('conflict')}</Banner> : null}
                    <Button label="Currency converter" variant="outline" onPress={()=>router.push('/more/currency')} />
                    <Field label={t('orderCode')} value={editDraft.ref} onChangeText={setField('ref')} autoCapitalize="characters" maxLength={64} />
                    <CurrencyPicker label="Buyer currency" value={editDraft.orderCurrency} onChange={setField('orderCurrency')} />
                    <Field label={t('orderValue')} value={editDraft.orderValueTaka} onChangeText={setNum('orderValueTaka')} keyboardType="decimal-pad" suffix={editDraft.orderCurrency} />
                    {editDraft.orderCurrency !== 'BDT' && (o.costing?.revenue_fx?.currency === editDraft.orderCurrency
                      ? <T>Using the reviewed buyer rate shown above.</T> : <RateInfo query={rates} from={editDraft.orderCurrency} to="BDT" />)}
                    <Field label={t('dateOrder')} value={editDraft.orderDate} onChangeText={setNum('orderDate')} placeholder="YYYY-MM-DD" />
                    <Field label={t('deliveryDate')} value={editDraft.deliveryDate} onChangeText={setNum('deliveryDate')} placeholder="YYYY-MM-DD" />
                    <OrderTermsFields section="payments" value={editDraft.terms} onChange={setTerms} prefilled={!o.payment_terms} />
                    <T>{t('buyer')}: {editDraft.customerName || t('noBuyer')}</T>
                    <CustomerPicker selectedId={editDraft.customerId} onSelect={(buyer) =>
                      setEditDraft((current) => current && { ...current, customerId: buyer.id, customerName: buyer.name })} />
                    {supplierId ? (
                      <>
                        <Packaging order={ref} value={editDraft.packaging} onApply={packaging => setEditDraft(prev=>prev && {...prev,packaging})} />
                        <CurrencyPicker label="Supplier currency" value={editDraft.costCurrency} onChange={setField('costCurrency')} />
                        <Field label={editDraft.packaging ? 'Supplier cost excluding packaging' : t('costAmount')} value={editDraft.costTaka} onChangeText={setNum('costTaka')} keyboardType="decimal-pad" suffix={editDraft.costCurrency} />
                        {editDraft.costCurrency !== 'BDT' && (o.costing?.cost_fx?.currency === editDraft.costCurrency
                          ? <T>Using the reviewed supplier rate shown above.</T> : <RateInfo query={rates} from={editDraft.costCurrency} to="BDT" />)}
                        <Field label="Fabric included in supplier cost (BDT, optional)" value={editDraft.fabric} onChangeText={setNum('fabric')} keyboardType="decimal-pad" />
                      </>
                    ) : null}
                    <Field label="Order quantity (pieces, optional)" value={editDraft.quantity} onChangeText={setNum('quantity')} keyboardType="number-pad" />
                    {!costingValid && <Banner tone="warn">Check the piece count and fabric share of supplier cost.</Banner>}
                    {supplierId ? <Field label={t('paymentDate')} value={editDraft.costDate} onChangeText={setNum('costDate')} placeholder="YYYY-MM-DD" /> : null}
                    <OrderTermsFields section="costs" value={editDraft.terms} onChange={setTerms} externalCostId={supplierId} />
                    {updateOrder.error instanceof ApiError && updateOrder.error.status === 422 ? (
                      <Banner tone="bad">{updateOrder.error.message}</Banner>
                    ) : null}
                    <Button
                      label={t('saveOrderChanges')}
                      busy={sendingWrite}
                      disabled={!canSubmitEdit}
                      onPress={() => {
                        if (!orderMinor || !explicit) return;
                        const body = {
                          public_ref: ref,
                          customer_id: editDraft.customerId,
                          order_date: editDraft.orderDate,
                          delivery_date: editDraft.deliveryDate,
                          order_value_minor: orderMinor,
                          costing,
                          ...explicit,
                          expected_version: editDraft.version,
                        };
                        void sendWrite({ operation: 'update_order', body });
                      }}
                    />
                  </Card>
                );
              })() : null}

              <Heading title={t('cashBaseline')} />
              <FactGrid items={[
                { label: t('openingCash'), value: r.opening_cash ? formatMoney(r.opening_cash.amount_minor, r.opening_cash.currency) : t('missing'),
                  note: r.opening_cash ? formatDay(r.opening_cash.as_of_date, lang, true) : undefined },
                { label: t('minReserve'), value: r.reserve_policy ? formatMoney(r.reserve_policy.min_reserve_minor, r.reserve_policy.currency) : t('missing'),
                  note: r.reserve_policy ? formatDay(r.reserve_policy.effective_date, lang, true) : undefined },
                ...(r.opening_balance_reconciliation ? [{ label: lang === 'bn' ? 'মূল্যায়নের ওপেনিং ব্যালেন্স' : 'Opening balance for evaluation',
                  value: formatMoney(r.opening_balance_reconciliation.engine_amount_minor, o.currency) }] : []),
              ]} />

              {r.obligations.length > 0 ? (
                <View style={{ gap: 6 }}>
                  <Heading title={t('obligations')} />
                  {r.forecast_reference_date ? (
                    <T style={{ color: colors.muted }}>
                      {lang === 'bn' ? 'পূর্বাভাসের ভিত্তি তারিখ' : 'Forecast reference date'} · {formatDay(r.forecast_reference_date, lang, true)}
                    </T>
                  ) : null}
                  <List>
                    {r.obligations.map((ob) => (
                      <LedgerRow
                        key={ob.id}
                        title={ob.description}
                        subtitle={[
                          formatDay(ob.event_date, lang, true),
                          ob.source,
                          ob.forecast_amount_minor != null && ob.forecast_date
                            && ob.forecast_amount_minor !== ob.amount_minor
                            ? `${lang === 'bn' ? 'চেক বাদে পূর্বাভাস' : 'Forecast outside linked cheques'} ${formatMoney(ob.forecast_amount_minor, o.currency)}`
                            : null,
                          ob.forecast_status === 'unscheduled' ? (lang === 'bn' ? 'পূর্বাভাসে নেই' : 'Excluded from forecast') : null,
                          ob.forecast_date && ob.forecast_status !== 'original'
                            ? `${ob.forecast_status === 'immediate' ? (lang === 'bn' ? 'এখনই পরিশোধযোগ্য' : 'Due immediately') : (lang === 'bn' ? 'সংশোধিত তারিখ' : 'Revised date')} · ${formatDay(ob.forecast_date, lang, true)}` : null,
                        ].filter(Boolean).join(' · ')}
                        amount={`${ob.direction === 'out' ? '−' : '+'}${formatMoney(ob.amount_minor, o.currency)}`}
                      />
                    ))}
                  </List>
                </View>
              ) : null}

              {r.assumptions.length > 0 ? (
                <Card style={{ gap: 4 }}>
                  <T style={{ color: colors.accentInk, fontFamily: fonts.textSemi }}>{t('assumptions')}</T>
                  {r.assumptions.map((item, idx) => (
                    <T key={idx} style={{ color: colors.muted, fontSize: 12 }}>{item}</T>
                  ))}
                </Card>
              ) : null}

              {accepted ? <Banner tone="good">{t('acceptedCashFlows')}</Banner> : null}
              {accepted && orderCancellations.data && orderCancellations.data.length > 0 ? (
                <Card style={{ gap: 6 }}>
                  <View style={{ flexDirection: 'row', justifyContent: 'space-between', alignItems: 'center' }}>
                    <T style={{ fontFamily: fonts.textBold, fontSize: 14 }}>
                      {lang === 'bn' ? 'অর্ডার বাতিল নথিভুক্ত' : 'Order cancellation recorded'}
                    </T>
                    <Pill tone="warn">
                      {lang === 'bn'
                        ? `বাতিল · সংস্করণ ${orderCancellations.data[0].revision}`
                        : `Cancelled · Rev ${orderCancellations.data[0].revision}`}
                    </Pill>
                  </View>
                  <T style={{ color: colors.muted, fontSize: 12 }}>
                    {formatDay(orderCancellations.data[0].cancellation_date, lang, true)} · {orderCancellations.data[0].evidence}
                  </T>
                  <T style={{ color: colors.muted, fontSize: 11 }}>
                    {lang === 'bn' ? 'নথিভুক্তির তারিখ' : 'Recorded'}:{' '}
                    {formatDay(orderCancellations.data[0].recorded_at.slice(0, 10), lang, true)}
                    {orderCancellations.data[0].correction_reason
                      ? ` · ${lang === 'bn' ? 'সংশোধনের কারণ' : 'Reason'}: ${orderCancellations.data[0].correction_reason}`
                      : ''}
                  </T>
                  {orderCancellations.data[0].statuses.map((st) => (
                    <T key={st.obligation_id} style={{ color: colors.muted, fontSize: 12 }}>
                      {st.direction === 'in'
                        ? (lang === 'bn' ? 'গ্রাহক প্রাপ্য' : 'Customer receivable')
                        : (lang === 'bn' ? 'সরবরাহকারী বিল' : 'Supplier payable')}
                      : {st.status} · {lang === 'bn' ? 'বাতিল' : 'cancelled'} {formatMoney(st.cancelled_minor, 'BDT')} ·{' '}
                      {lang === 'bn' ? 'বাকি' : 'remaining'} {formatMoney(st.remaining_minor, 'BDT')}
                    </T>
                  ))}
                  {orderCancellations.data[0].pending_cheques?.length ? (
                    <Banner tone="warn">
                      {lang === 'bn'
                        ? `অমীমাংসিত চেক (${orderCancellations.data[0].pending_cheques.length}): বাতিল প্রাপ্য পুনরায় চালু হবে না; পরে ক্লিয়ার হলে নগদ হিসাবে সমন্বয়ের জন্য চিহ্নিত হবে।`
                        : `Pending cheques (${orderCancellations.data[0].pending_cheques.length}): ${orderCancellations.data[0].pending_cheques.map((c) => `${c.reference} (${formatMoney(c.amount_minor, 'BDT')}, ${c.status})`).join(', ')}. Later clearance is recorded as actual cash and flagged for reconciliation.`}
                    </Banner>
                  ) : null}
                  {(orderCancellations.data[0].flows ?? []).map((fl) => (
                    <T key={fl.id} style={{ color: colors.muted, fontSize: 12 }}>
                      {fl.kind.replace(/_/g, ' ')} · {formatDay(fl.effective_date, lang, true)} ·{' '}
                      {formatMoney(fl.amount_minor, 'BDT')} ({lang === 'bn' ? 'বাকি' : 'remaining'}{' '}
                      {formatMoney(fl.remaining_minor, 'BDT')})
                    </T>
                  ))}
                  {orderCancellations.data.length > 1 ? (
                    <View style={{ gap: 2, marginTop: 4 }}>
                      <T style={{ fontSize: 11, color: colors.accentInk, fontFamily: fonts.textSemi }}>
                        {lang === 'bn' ? 'পূর্ববর্তী সংস্করণ' : 'Revision history'}
                      </T>
                      {orderCancellations.data.slice(1).map((hist) => (
                        <T key={hist.id} style={{ fontSize: 11, color: colors.muted }}>
                          Rev {hist.revision} · {formatDay(hist.cancellation_date, lang, true)} · {hist.evidence}
                          {hist.correction_reason ? ` (${hist.correction_reason})` : ''}
                        </T>
                      ))}
                    </View>
                  ) : null}
                  {canApprove(role) ? (
                    <Button
                      variant="outline"
                      label={lang === 'bn' ? 'বাতিল সংশোধন করুন' : 'Correct cancellation'}
                      onPress={() => {
                        const latest = orderCancellations.data![0];
                        recordCancellation.reset();
                        correctCancellation.reset();
                        setCorrectingCancellationId(latest.id);
                        setCancelDate(latest.cancellation_date);
                        setCancelEvidence(latest.evidence);
                        setCancelReason('');
                        const nextChoices: Record<string, 'committed' | 'avoided'> = {};
                        latest.statuses.forEach((st) => {
                          if (st.direction === 'out' && (st.status === 'committed' || st.status === 'avoided')) {
                            nextChoices[st.obligation_id] = st.status;
                          }
                        });
                        setCostChoices(nextChoices);
                        setCancelFlows(
                          (latest.flows ?? []).map((fl) => ({
                            kind: fl.kind,
                            amount_minor: fl.amount_minor,
                            effective_date: fl.effective_date,
                            certainty: fl.certainty,
                            note: fl.note,
                          })),
                        );
                        setCancelSheetOpen(true);
                      }}
                    />
                  ) : null}
                </Card>
              ) : accepted && canApprove(role) ? (
                <Button
                  variant="outline"
                  label={lang === 'bn' ? 'সম্পূর্ণ বাতিল নথিভুক্ত করুন' : 'Record full cancellation'}
                  onPress={() => {
                    recordCancellation.reset();
                    correctCancellation.reset();
                    setCorrectingCancellationId(null);
                    setCancelReason('');
                    setCancelFlows([]);
                    setCancelSheetOpen(true);
                  }}
                />
              ) : null}
              {accepted && canApprove(role) ? (
                <Sheet
                  open={cancelSheetOpen}
                  onClose={() => {
                    if (!recordCancellation.isPending && !correctCancellation.isPending) {
                      setCancelSheetOpen(false);
                    }
                  }}
                  title={
                    correctingCancellationId
                      ? (lang === 'bn' ? 'বাতিল সংশোধন করুন' : 'Correct cancellation')
                      : (lang === 'bn' ? 'সম্পূর্ণ বাতিল নথিভুক্ত করুন' : 'Record full cancellation')
                  }
                  closeLabel={t('cancel')}
                  icon="close"
                >
                  {r.opening_cash?.as_of_date && cancelDate.trim() && cancelDate.trim() < r.opening_cash.as_of_date ? (
                    <Banner tone="warn">
                      {lang === 'bn'
                        ? `কার্যকর তারিখ প্রারম্ভিক নগদের কাটঅফ (${r.opening_cash.as_of_date}) এর আগের; সমন্বিত নগদ সংরক্ষিত থাকবে।`
                        : `Late cancellation: effective date precedes the opening cash cutoff (${r.opening_cash.as_of_date}); reconciled pre-cutoff cash is preserved.`}
                    </Banner>
                  ) : null}
                  {r.findings.some((f) => f.code === 'OPENING_RECONCILIATION_REQUIRED') ? (
                    <Banner tone="bad">
                      {lang === 'bn'
                        ? 'অসমন্বিত প্রাক-কাটঅফ নগদ এন্ট্রি রয়েছে; নতুন সিদ্ধান্তের আগে Cash সেটিংসে সমন্বয় করুন।'
                        : 'Unresolved pre-cutoff cash evidence exists; reconcile it in Cash settings before issuing a new verdict.'}
                    </Banner>
                  ) : null}
                  <Field
                    label={lang === 'bn' ? 'কার্যকর তারিখ (YYYY-MM-DD)' : 'Effective date (YYYY-MM-DD)'}
                    value={cancelDate}
                    onChangeText={setCancelDate}
                    placeholder="YYYY-MM-DD"
                  />
                  <Field
                    label={lang === 'bn' ? 'প্রমাণ' : 'Evidence'}
                    value={cancelEvidence}
                    onChangeText={setCancelEvidence}
                    placeholder={lang === 'bn' ? 'যেমন: ক্রেতার ইমেইল বাতিল' : 'e.g. Buyer cancellation email'}
                  />
                  {correctingCancellationId ? (
                    <Field
                      label={lang === 'bn' ? 'সংশোধনের কারণ' : 'Correction reason'}
                      value={cancelReason}
                      onChangeText={setCancelReason}
                      placeholder={lang === 'bn' ? 'যেমন: ফেরত পরিমাণ পুনর্নির্ধারণ' : 'e.g. Negotiated lower refund'}
                    />
                  ) : null}
                    {(() => {
                      const orderObIds = new Set(
                        obligationItems
                          .filter((ob) => ob.accepted_order_id === id)
                          .map((ob) => ob.id),
                      );
                      const pendingCheques = (cheques.data ?? []).filter(
                        (c) =>
                          orderObIds.has(c.obligation_id) &&
                          (c.status === 'received' || c.status === 'deposited'),
                      );
                      return pendingCheques.length > 0 ? (
                        <Banner tone="warn">
                          {lang === 'bn'
                            ? `অমীমাংসিত চেক পর্যালোচনা: ${pendingCheques.map((c) => `${c.reference} (${formatMoney(c.amount_minor, 'BDT')})`).join(', ')} — ইতিহাস সংরক্ষিত থাকবে এবং বাতিল প্রাপ্য আদায়যোগ্য থাকবে না।`
                            : `Pending cheques to review: ${pendingCheques.map((c) => `${c.reference} (${formatMoney(c.amount_minor, 'BDT')}, ${c.status})`).join(', ')}. History is preserved, the cancelled receivable stays non-collectible, and any later clearance is flagged for reconciliation.`}
                        </Banner>
                      ) : null;
                    })()}
                  {obligationItems
                    .filter((ob) => ob.accepted_order_id === id && ob.direction === 'out' && ob.settled_minor !== ob.original_amount_minor)
                    .map((ob) => {
                      const chosen = costChoices[ob.id] ?? 'committed';
                      return (
                        <View key={ob.id} style={{ gap: 6 }}>
                          <T style={{ fontSize: 12, color: colors.muted }}>
                            {ob.description} ({formatMoney(ob.remaining_minor, 'BDT')})
                          </T>
                          <View style={{ flexDirection: 'row', gap: 8 }}>
                            <Button
                              variant={chosen === 'committed' ? 'primary' : 'outline'}
                              label={lang === 'bn' ? 'পরিশোধযোগ্য' : 'Still payable'}
                              onPress={() => setCostChoices((prev) => ({ ...prev, [ob.id]: 'committed' }))}
                            />
                            <Button
                              variant={chosen === 'avoided' ? 'primary' : 'outline'}
                              label={lang === 'bn' ? 'এড়ানো খরচ' : 'Avoided'}
                              onPress={() => setCostChoices((prev) => ({ ...prev, [ob.id]: 'avoided' }))}
                            />
                          </View>
                        </View>
                      );
                    })}
                  <View style={{ gap: 6 }}>
                    <T style={{ fontSize: 12, color: colors.accentInk, fontFamily: fonts.textSemi }}>
                      {lang === 'bn' ? 'সম্মত বাতিল প্রবাহ (ঐচ্ছিক)' : 'Agreed cancellation cash flows (optional)'}
                    </T>
                    <View style={{ flexDirection: 'row', flexWrap: 'wrap', gap: 6 }}>
                      {(
                        [
                          ['advance_refund', lang === 'bn' ? 'অগ্রিম ফেরত' : 'Advance refund'],
                          ['supplier_cancellation_charge', lang === 'bn' ? 'সরবরাহকারী চার্জ' : 'Supplier charge'],
                          ['customer_compensation', lang === 'bn' ? 'ক্ষতিপূরণ' : 'Compensation'],
                          ['salvage_proceeds', lang === 'bn' ? 'পুনর্বিক্রয় আয়' : 'Resale proceeds'],
                        ] as const
                      ).map(([k, lbl]) => (
                        <Button
                          key={k}
                          variant={cancelFlowKind === k ? 'primary' : 'outline'}
                          label={lbl}
                          onPress={() => setCancelFlowKind(k)}
                        />
                      ))}
                    </View>
                    <Field
                      label={lang === 'bn' ? 'পরিমাণ (পয়সা / minor)' : 'Amount (minor units)'}
                      value={cancelFlowAmount}
                      onChangeText={setCancelFlowAmount}
                      placeholder="e.g. 200000"
                    />
                    <Field
                      label={lang === 'bn' ? 'প্রবাহের তারিখ (YYYY-MM-DD)' : 'Flow date (YYYY-MM-DD)'}
                      value={cancelFlowDate}
                      onChangeText={setCancelFlowDate}
                      placeholder="YYYY-MM-DD"
                    />
                    <Button
                      variant="outline"
                      label={lang === 'bn' ? 'প্রবাহ যোগ করুন' : 'Add flow'}
                      disabled={!/^\d+$/.test(cancelFlowAmount.trim()) || cancelFlowAmount.trim() === '0' || !cancelFlowDate.trim()}
                      onPress={() => {
                        setCancelFlows((prev) => [
                          ...prev,
                          {
                            kind: cancelFlowKind,
                            amount_minor: cancelFlowAmount.trim(),
                            effective_date: cancelFlowDate.trim(),
                            certainty: 'confirmed',
                          },
                        ]);
                        setCancelFlowAmount('');
                      }}
                    />
                    {cancelFlows.map((fl, idx) => (
                      <View key={`${fl.kind}-${idx}`} style={{ flexDirection: 'row', justifyContent: 'space-between', alignItems: 'center' }}>
                        <T style={{ fontSize: 12, color: colors.muted }}>
                          {fl.kind.replace(/_/g, ' ')} · {fl.effective_date} · {formatMoney(fl.amount_minor, 'BDT')}
                        </T>
                        <Button
                          variant="outline"
                          label={lang === 'bn' ? 'সরান' : 'Remove'}
                          onPress={() => setCancelFlows((prev) => prev.filter((_, i) => i !== idx))}
                        />
                      </View>
                    ))}
                  </View>
                  {obligations.isFetchNextPageError ? <Banner tone="bad">{t('errorGeneric')}</Banner> : null}
                  {obligations.hasNextPage ? (
                    <Button
                      variant="outline"
                      label={t(obligations.isFetchNextPageError ? 'retry' : 'loadMoreObligations')}
                      busy={obligations.isFetchingNextPage}
                      disabled={obligations.isFetching}
                      onPress={() => void obligations.fetchNextPage()}
                    />
                  ) : null}
                  {(recordCancellation.error || correctCancellation.error) ? (
                    <Banner tone="bad">
                      {(() => {
                        const err = correctCancellation.error ?? recordCancellation.error;
                        if (err instanceof ApiError) {
                          return err.status === 409 ? err.message || t('conflict') : err.message || t('errorGeneric');
                        }
                        return t('errorGeneric');
                      })()}
                    </Banner>
                  ) : null}
                  {obligations.isError || obligations.isFetchNextPageError || cheques.isError ? (
                    <>
                      <Banner tone="bad">{t('errorGeneric')}</Banner>
                      <Button variant="outline" label={t('retry')} onPress={() => {
                        void obligations.refetch();
                        void cheques.refetch();
                      }} />
                    </>
                  ) : null}
                  <Button
                    label={
                      correctingCancellationId
                        ? (lang === 'bn' ? 'সংশোধন সংরক্ষণ করুন' : 'Save correction')
                        : (lang === 'bn' ? 'বাতিল সংরক্ষণ করুন' : 'Save cancellation')
                    }
                    busy={recordCancellation.isPending || correctCancellation.isPending}
                    disabled={
                      !obligations.isSuccess || obligations.hasNextPage || !cheques.isSuccess ||
                      !cancelDate.trim() ||
                      !cancelEvidence.trim() ||
                      (Boolean(correctingCancellationId) && !cancelReason.trim())
                    }
                    onPress={() => {
                      const openPayables = obligationItems.filter(
                        (ob) => ob.accepted_order_id === id && ob.direction === 'out' && ob.settled_minor !== ob.original_amount_minor,
                      );
                      const previousCancellation = orderCancellations.data?.find(
                        (entry) => entry.id === correctingCancellationId,
                      );
                      const baseBody = {
                        unrecovered_spend: previousCancellation?.unrecovered_spend ?? "open",
                        written_off_amount_minor: previousCancellation?.written_off_amount_minor,
                        expected_version: r.version,
                        expected_financial_revision: r.financial_revision,
                        cancellation_date: cancelDate.trim(),
                        evidence: cancelEvidence.trim(),
                        cost_statuses: openPayables.map((ob) => ({
                          obligation_id: ob.id,
                          status: costChoices[ob.id] ?? ('committed' as const),
                        })),
                        flows: cancelFlows,
                      };
                      const digest = JSON.stringify({
                        cid: correctingCancellationId,
                        reason: cancelReason.trim(),
                        ...baseBody,
                      });
                      if (
                        cancelKey.current?.businessId !== businessId ||
                        cancelKey.current.orderId !== id ||
                        cancelKey.current.digest !== digest
                      ) {
                        cancelKey.current = { businessId, orderId: id, digest, key: newIdempotencyKey() };
                      }
                      if (correctingCancellationId) {
                        correctCancellation.mutate(
                          {
                            cancellationId: correctingCancellationId,
                            body: { ...baseBody, reason: cancelReason.trim() },
                            key: cancelKey.current.key,
                          },
                          { onSuccess: () => setCancelSheetOpen(false) },
                        );
                      } else {
                        recordCancellation.mutate(
                          { body: baseBody, key: cancelKey.current.key },
                          { onSuccess: () => setCancelSheetOpen(false) },
                        );
                      }
                    }}
                  />
                </Sheet>
              ) : null}
              {!accepted && r.is_stale ? <Banner tone="warn">{t('stale')}</Banner> : null}

              {!accepted && r.findings.map((finding, idx) => (
                <Banner key={`${finding.code}-${idx}`} tone={finding.blocking ? 'bad' : 'warn'}>{finding.message}</Banner>
              ))}

              {!accepted && coverage.data?.input_version === r.input_version &&
              coverage.data.financial_revision === r.financial_revision ? (
                <>
                  {coverage.data.requirement?.required_through ? (
                    <Banner tone={coverage.data.requirement.blocking ? 'warn' : 'soft'}>
                      {t('recordsRequiredThrough')} {formatDay(coverage.data.requirement.required_through, lang, true)}
                      {coverage.data.requirement.blocking ? `. ${t('recordsWhyWithheld')}` : ''}
                    </Banner>
                  ) : null}
                  {coverage.data.requirement?.required_through && coverage.data.requirement.blocking ? (
                    <Button variant="outline" label={t('recordsOpenSettings')} onPress={() => router.push('/more/settings')} />
                  ) : null}
                  {coverage.data.requirement?.required_through ? null : (
                    coverage.data.findings.filter((finding) => !r.findings.some((item) => item.code === finding.code))
                      .map((finding) => <Banner key={finding.code} tone="warn">{finding.message}</Banner>)
                  )}
                </>
              ) : null}
              {!accepted && coverage.isError ? (
                <Button variant="outline" label={t('cashSettingsReload')} onPress={() => {
                  void review.refetch();
                  void coverage.refetch();
                }} />
              ) : null}
              {accepted ? null : r.confirmed_snapshot ? (
                <>
                  <Banner tone="good">
                    {t('inputsConfirmed')} · {r.confirmed_snapshot.snapshot_hash.slice(0, 12)} · {formatDay(r.confirmed_snapshot.confirmed_at.slice(0, 10), lang, true)}
                  </Banner>

                  {askPanel}

                  {writable && o.payment_terms && !editing && !r.is_stale && storedWrites && !nextStoredWrite ? (
                    <ConfirmedOrderFit
                      key={`${commandScope}:${r.confirmed_snapshot.snapshot_id}:${r.input_version}:${r.financial_revision}:${r.forecast_reference_date}`}
                      businessId={businessId}
                      review={r}
                      onRefresh={() => void review.refetch()}
                      onEdit={(proposal, costDates) => {
                        updateOrder.reset();
                        reopenOrder.reset();
                        const draft = draftFromOrder(o);
                        setEditDraft({
                          ...draft,
                          terms: {
                            ...draft.terms,
                            ...proposal,
                            costs: draft.terms.costs.map((cost) => ({ ...cost, date: costDates[cost.id] ?? cost.date })),
                          },
                        });
                        setEditing(true);
                      }}
                    />
                  ) : null}

                  {evaluate.error ? (
                    <Banner tone="bad">
                      {t(evaluate.error instanceof ApiError && evaluate.error.status === 409 ? 'conflict' : 'errorGeneric')}
                    </Banner>
                  ) : null}

                  {evaluate.data?.status === 'failed' || pendingOp.data?.status === 'failed' ? (
                    <Banner tone="warn">
                      {t('evalFailed')}: {(pendingOp.data ?? evaluate.data)?.error_message ?? (pendingOp.data ?? evaluate.data)?.error_code}
                    </Banner>
                  ) : null}
                  {pendingOp.isError ? (
                    <>
                      <Banner tone="warn">{t('errorGeneric')}</Banner>
                      <Button variant="outline" label={t('retry')} onPress={() => void pendingOp.refetch()} />
                    </>
                  ) : null}

                  {writable && (!r.order.live_evaluation_id || evaluation.data?.is_stale) ? (
                    <Button
                      label={t('evaluateOrder')}
                      busy={evaluate.isPending || isPollingOp}
                      onPress={() => {
                        const snap = r.confirmed_snapshot;
                        if (!snap) return;
                        const evalBody: MobileEvaluateOrderRequest = {
                          snapshot_id: snap.snapshot_id,
                          expected_version: r.version,
                          expected_input_version: r.input_version,
                          expected_financial_revision: r.financial_revision,
                        };
                        void (async () => {
                          const persisted = await prepareOrderCommand({
                            userScope,
                            businessId,
                            orderId: id,
                            operation: 'evaluate_order',
                            expectedVersion: r.version,
                            body: evalBody,
                          });
                          const sent = {
                            businessId,
                            orderId: id,
                            key: persisted.key,
                            body: persisted.body,
                          };
                          if (mountedCommandScope.current !== commandScope) return;
                          evaluate.mutate(sent, {
                            onSuccess: (op) => {
                              void clearOrderCommand(userScope, businessId, id, 'evaluate_order', sent.key).catch(handleCommandStorageError);
                              if (op.status === 'pending' || op.status === 'running') {
                                setPendingOpId(op.operation_id);
                                return;
                              }
                              setPendingOpId(null);
                            },
                            onError: (error) => {
                              if (isTerminalClientError(error)) {
                                void clearOrderCommand(userScope, businessId, id, 'evaluate_order', sent.key).catch(handleCommandStorageError);
                              }
                            },
                          });
                        })().catch(handleCommandStorageError);
                      }}
                    />
                  ) : null}

                  {evalId ? (
                    <QueryBoundary q={evaluation}>
                      {(ev) => {
                        const savedPlan = ev.summary?.current_plan;
                        const scenarioLabels = {
                          base: 'scenarioBase', downside: 'scenarioDownside', severe: 'scenarioSevere',
                        } as const;
                        const headlineScenario = savedPlan?.headline.scenario ?? 'base';
                        const savedPlanScenario = ev.as_is.scenarios.find((s) => s.scenario === headlineScenario) ?? ev.as_is.scenarios[0];
                        const verdictKeys = {
                          accept_as_is: 'verdictAcceptAsIs',
                          accept_with_changes: 'verdictAcceptWithChanges',
                          decline_or_renegotiate: 'verdictDecline',
                          needs_input: 'verdictWithheld',
                        } as const;
                        const summaryVerdicts = {
                          safe: 'verdictAcceptAsIs',
                          adjust: 'verdictAcceptWithChanges',
                          unsafe: 'verdictDecline',
                          not_safe: 'verdictDecline',
                          review: 'verdictWithheld',
                        } as const;
                        const withheld = ev.summary ? ev.summary.verdict === 'withheld' : ev.decision === 'needs_input';
                        const legacyRecommendation = !ev.summary || ev.summary.legacy?.consistent
                          ? ev.recommended_option_key
                          : null;
                        const canAccept = !!o.payment_terms && canApprove(role) &&
                          ev.summary?.verdict === 'final' && savedPlan?.eligible_to_accept === true &&
                          !ev.is_stale && ev.id === o.live_evaluation_id &&
                          ev.snapshot_id === r.confirmed_snapshot?.snapshot_id;
                        const riskMeta = {
                          safe: { tone: 'good' as const, key: 'safe' as const },
                          conditional: { tone: 'warn' as const, key: 'conditionalRisk' as const },
                          unsafe: { tone: 'bad' as const, key: 'unsafe' as const },
                          review: { tone: 'warn' as const, key: 'verdictWithheld' as const },
                        }[ev.risk_level];
                        const activeOption =
                          activeOptionKey === 'accept_as_is'
                            ? ev.as_is
                            : ev.counter_terms.find((c) => c.option_key === activeOptionKey) ?? ev.as_is;
                        const activeBase =
                          activeOption.scenarios.find((s) => s.scenario === 'base') ?? activeOption.scenarios[0];

                        return (
                          <View style={{ gap: 12 }}>
                            {ev.is_stale || ev.id !== r.order.live_evaluation_id ||
                            ev.snapshot_id !== r.confirmed_snapshot?.snapshot_id ? (
                              <Banner tone="warn">{t('stale')}</Banner>
                            ) : null}

                            {withheld ? (
                              <Banner tone="warn">
                                {ev.summary?.coverage.blocking && ev.summary.coverage.required_through
                                  ? `${t('recordsRequiredThrough')} ${formatDay(ev.summary.coverage.required_through, lang, true)}. ${ev.summary.coverage.covered_through
                                    ? `${t('recordsCoverageDate')} ${formatDay(ev.summary.coverage.covered_through, lang, true)}.`
                                    : t('recordsCoverageUnknown')}`
                                  : ev.summary?.messages[0]?.message ?? t('verdictWithheld')}
                                {ev.summary?.coverage.blocking ? ` ${t('recordsWhyWithheld')}` : ''}
                              </Banner>
                            ) : null}
                            {withheld && ev.summary?.coverage.blocking ? (
                              <Button variant="outline" label={t('recordsOpenSettings')} onPress={() => router.push('/more/settings')} />
                            ) : null}
                            <Card style={{ gap: 8 }}>
                              <T style={{ fontFamily: fonts.textBold }}>
                                {!ev.summary ? t('historicalFigures') : t('savedPlanResult')}
                              </T>
                              <T>{t(scenarioLabels[headlineScenario])}</T>
                              <View style={{ flexDirection: 'row', alignItems: 'center', justifyContent: 'space-between', gap: 8 }}>
                                <T style={{ fontFamily: fonts.textBold, fontSize: 15, flex: 1 }}>
                                  {t(ev.summary ? summaryVerdicts[ev.summary.status] : verdictKeys[ev.decision])}
                                </T>
                                {!ev.summary ? <Pill tone={riskMeta.tone}>{t(riskMeta.key)}</Pill> : null}
                              </View>
                              {savedPlan || !ev.summary ? <SummaryRow
                                label={t('minCash')}
                                value={formatMoney(savedPlan?.headline.lowest_cash_minor ?? savedPlanScenario.lowest_balance_minor, ev.currency)}
                              /> : null}
                              {savedPlan || !ev.summary ? <SummaryRow
                                label={t('fundingGap')}
                                value={formatMoney(savedPlan?.headline.extra_cash_needed_minor ?? savedPlanScenario.max_funding_gap_minor, ev.currency)}
                              /> : null}
                              {savedPlan?.headline.first_shortfall_date ? (
                                <SummaryRow label={t('firstOrderBreach')}
                                  value={formatDay(savedPlan.headline.first_shortfall_date, lang, true)} />
                              ) : null}
                              {savedPlan ? <SummaryRow
                                label={lang === 'bn' ? 'নিট মুনাফা' : 'Net profit'}
                                value={formatMoney(savedPlan.net_profit_minor, ev.currency)}
                                last
                              /> : null}
                              {!ev.summary && savedPlanScenario.first_reserve_shortfall_date ? (
                                <SummaryRow
                                  label={t('firstReserveShortfall')}
                                  value={formatDay(savedPlanScenario.first_reserve_shortfall_date, lang, true)}
                                  last={!savedPlanScenario.first_order_caused_breach_date}
                                />
                              ) : null}
                              {!ev.summary && savedPlanScenario.first_order_caused_breach_date ? (
                                <SummaryRow
                                  label={t('firstOrderBreach')}
                                  value={formatDay(savedPlanScenario.first_order_caused_breach_date, lang, true)}
                                  last
                                />
                              ) : null}
                            </Card>

                            {savedPlan?.policy_violations.map((violation) => (
                              <Banner key={String(violation.rule)} tone="warn">
                                {violation.rule === 'MAX_ADVANCE' ? t('cashAdvanceCapExceeded')
                                  : violation.rule === 'RESERVE_BUFFER' ? t('cashReserveBufferBreached')
                                  : String(violation.message ?? violation.rule)}
                              </Banner>
                            ))}
                            {savedPlan?.scenarios.filter((scenario) => scenario.scenario !== headlineScenario).map((scenario) => (
                              <Card key={scenario.scenario} style={{ gap: 8 }}>
                                <T style={{ fontFamily: fonts.textBold }}>{t(scenarioLabels[scenario.scenario])}</T>
                                <SummaryRow label={t('minCash')} value={formatMoney(scenario.lowest_cash_minor, ev.currency)} />
                                <SummaryRow label={t('fundingGap')} value={formatMoney(scenario.extra_cash_needed_minor, ev.currency)} last />
                              </Card>
                            ))}

                            {ev.summary ? (
                              <T style={{ color: colors.muted }}>
                                {lang === 'bn' ? 'পুরোনো হিসাবের তুলনা' : 'Legacy comparison figures'}
                              </T>
                            ) : null}
                            {activeBase.cancellations && activeBase.cancellations.length > 0 ? (
                              <Card style={{ gap: 8 }}>
                                <T style={{ fontFamily: fonts.textBold, fontSize: 14, color: colors.accentInk }}>
                                  {lang === 'bn' ? 'বাতিলের প্রভাব (মূল মুনাফা থেকে পৃথক)' : 'Cancellation impact (separate from projected profit)'}
                                </T>
                                <SummaryRow
                                  label={lang === 'bn' ? 'মূল অনুমিত মুনাফা' : 'Original projected profit'}
                                  value={formatMoney(activeOption.base_incremental_profit_minor, ev.currency)}
                                />
                                {activeBase.cancellations.map((ef) => (
                                  <View key={ef.cancellation_id} style={{ gap: 4 }}>
                                    <SummaryRow
                                      label={lang === 'bn' ? 'বাতিলের নগদ প্রভাব' : 'Cancellation cash effect'}
                                      value={formatMoney(ef.cash_effect_minor, ev.currency)}
                                    />
                                    <SummaryRow
                                      label={lang === 'bn' ? 'অপুনরুদ্ধারকৃত ব্যয়' : 'Unrecovered spending'}
                                      value={formatMoney(ef.unrecovered_spend_minor, ev.currency)}
                                    />
                                    <SummaryRow
                                      label={lang === 'bn' ? 'নিশ্চিত ক্ষতি (অবলোপন)' : 'Confirmed loss'}
                                      value={formatMoney(ef.confirmed_loss_minor, ev.currency)}
                                      last
                                    />
                                  </View>
                                ))}
                              </Card>
                            ) : null}

                            <QueryBoundary q={series}>
                              {(chart) => chart.points.length > 0 ? (
                                <Card style={{ gap: 8 }}>
                                  <T style={{ color: colors.accentInk, fontFamily: fonts.textSemi }}>
                                    {t('cashTimeline')} · {activeOption.option_key}
                                  </T>
                                  <ResultChart
                                    points={chart.points}
                                    firstBreach={activeBase.first_breach_date}
                                    minimum={activeBase.lowest_balance_minor}
                                    unsafe={!ev.summary && !withheld && !activeBase.hard_feasible}
                                    currency={ev.currency}
                                    markers={[]}
                                    showBaseline
                                  />
                                </Card>
                              ) : null}
                            </QueryBoundary>

                            {ev.counter_terms.length > 0 ? (
                              <View style={{ gap: 6 }}>
                                <T style={{ color: colors.accentInk }}>{ev.summary ? (lang === 'bn' ? 'বিকল্প শর্তের তুলনা' : 'Compare counter-terms') : t('counterTerms')}</T>
                                <List>
                                  <Row
                                    icon={ev.as_is.meets_target ? 'check' : 'alert'}
                                    title={t('tabAsIs')}
                                    onPress={() => setSelectedOption('accept_as_is')}
                                  />
                                  {ev.counter_terms.map((opt) => {
                                    const parts = [
                                      opt.deposit_pct > 0 ? `${t('depositTerm')} ${opt.deposit_pct}%` : null,
                                      opt.extension_days > 0 ? `${t('extensionTerm')} +${opt.extension_days}d` : null,
                                    ].filter(Boolean);
                                    const label = parts.length > 0 ? parts.join(' · ') : opt.option_key;
                                    const selected = activeOptionKey === opt.option_key;
                                    return (
                                      <Row
                                        key={opt.option_key}
                                        icon={opt.meets_target ? 'check' : 'alert'}
                                        title={label}
                                        sub={opt.option_key === legacyRecommendation ? t('recommended') : opt.option_key}
                                        right={<T fig style={{ color: selected ? colors.accentInk : colors.ink }}>{formatMoney(opt.base_incremental_profit_minor, ev.currency)}</T>}
                                        onPress={() => setSelectedOption(opt.option_key)}
                                      />
                                    );
                                  })}
                                </List>
                              </View>
                            ) : null}

                            {ev.assumptions.filter((item) => !r.assumptions.includes(item)).map((item) => (
                              <T key={item} style={{ color: colors.muted, fontSize: 12 }}>{item}</T>
                            ))}
                            <T style={{ color: colors.muted, fontSize: 12 }}>
                              {ev.engine_version} · {formatDay(ev.evaluated_at.slice(0, 10), lang, true)}
                            </T>
                            <ResultSummary
                              text={[
                                t('orderValue') + ' · ' + formatMoney(o.order_value_minor, ev.currency),
                                activeOptionKey + ' · ' + t(activeBase.hard_feasible ? 'safe' : 'unsafe'),
                                `OrderFit · ${r.order.public_ref}`,
                                `${t(verdictKeys[ev.decision])} (${t(riskMeta.key)})`,
                                `${t('currencyLabel')}: ${ev.currency}`,
                                `${t('savedAt')}: ${ev.evaluated_at}`,
                                `${t('minCash')}: ${formatMoney(savedPlanScenario.lowest_balance_minor, ev.currency)}`,
                                `${t('fundingGap')}: ${formatMoney(savedPlanScenario.max_funding_gap_minor, ev.currency)}`,
                                savedPlanScenario.first_reserve_shortfall_date
                                  ? `${t('firstReserveShortfall')}: ${formatDay(savedPlanScenario.first_reserve_shortfall_date, lang, true)}`
                                  : null,
                                savedPlanScenario.first_order_caused_breach_date
                                  ? `${t('firstOrderBreach')}: ${formatDay(savedPlanScenario.first_order_caused_breach_date, lang, true)}`
                                  : null,
                              ]
                                .filter(Boolean)
                                .join('\n')}
                            />
                            {proposal && ev.id !== proposal.evaluationId && !ev.is_stale && ev.id === o.live_evaluation_id && ev.summary?.verdict === 'final' ? (
                              <Button label="Review payment plan" onPress={() => router.replace({
                                pathname: '/deals/[id]/decision', params: { id, step: 'review', reviewed: ev.id },
                              })} />
                            ) : !proposal && canAccept ? (
                              <>
                                <Button label={t('acceptOrder')} onPress={() => { accept.reset(); setAcceptEvaluationId(ev.id); }} />
                                <Sheet
                                  open={acceptEvaluationId === ev.id}
                                  onClose={() => { if (!accept.isPending) setAcceptEvaluationId(null); }}
                                  title={t('acceptOrder')}
                                  closeLabel={t('cancel')}
                                >
                                  <T>{t('acceptOrderExplain')}</T>
                                  {accept.error ? <Banner tone="bad">{t(accept.error instanceof ApiError && accept.error.status === 409 ? 'conflict' : 'errorGeneric')}</Banner> : null}
                                  <Button
                                    label={t('confirmAcceptOrder')}
                                    busy={accept.isPending}
                                    onPress={() => {
                                      if (acceptanceKey.current?.businessId !== businessId || acceptanceKey.current.evaluationId !== ev.id) {
                                        acceptanceKey.current = { businessId, evaluationId: ev.id, key: newIdempotencyKey() };
                                      }
                                      accept.mutate(acceptanceKey.current, { onSuccess: () => setAcceptEvaluationId(null) });
                                    }}
                                  />
                                </Sheet>
                              </>
                            ) : null}
                            {accept.error instanceof ApiError && accept.error.status === 409 ? (
                              <Banner tone="warn">{t('conflict')}</Banner>
                            ) : null}
                            {writable && activeOption.kind === 'accept' && activeOption.hard_feasible && !ev.is_stale ? (
                              <Button
                                label={t('prepareMessage')}
                                trailingIcon="send"
                                onPress={() =>
                                  router.push({
                                    pathname: '/deals/[id]/negotiate',
                                    params: { id, optionKey: activeOption.option_key },
                                  })
                                }
                              />
                            ) : writable && !ev.is_stale ? (
                              <Button
                                label={t('whatIfTitle')}
                                variant="outline"
                                onPress={() =>
                                  router.push({
                                    pathname: '/deals/[id]/negotiate',
                                    params: { id, optionKey: activeOption.option_key },
                                  })
                                }
                              />
                            ) : null}
                          </View>
                        );
                      }}
                    </QueryBoundary>
                  ) : null}
                </>
              ) : (
                <>
                  {!writable ? <Banner tone="soft">{t('riskOnly')}</Banner> : null}
                  {writable && warnings.length > 0 && hash ? (
                    <Pressable
                      accessibilityRole="checkbox"
                      aria-checked={acknowledged === hash}
                      accessibilityState={{ checked: acknowledged === hash }}
                      onPress={() => setAcknowledged(acknowledged === hash ? null : hash)}
                      style={{ minHeight: 48, justifyContent: 'center' }}
                    >
                      <T style={{ color: colors.accentInk }}>{acknowledged === hash ? '☑' : '☐'} {t('confirmWarnings')}</T>
                    </Pressable>
                  ) : null}
                  {confirm.error ? (
                    <Banner tone="bad">
                      {t(confirm.error instanceof ApiError && confirm.error.status === 409 ? 'conflict' : 'errorGeneric')}
                    </Banner>
                  ) : null}
                  {confirm.error instanceof ApiError && confirm.error.status === 409 ? (
                    <Button variant="outline" label={t('refreshReview')} onPress={() => { confirm.reset(); void review.refetch(); }} />
                  ) : null}
                  {writable ? (
                    <Button
                      label={t('confirmInputs')}
                      busy={confirm.isPending}
                      disabled={!hash || blocked || (warnings.length > 0 && acknowledged !== hash)}
                      onPress={() => {
                        if (!hash) return;
                        const confirmBody = {
                          expected_version: r.version,
                          expected_input_version: r.input_version,
                          expected_financial_revision: r.financial_revision,
                          snapshot_hash: hash,
                          acknowledged_warning_codes: warnings.map((w) => w.code),
                        };
                        void (async () => {
                          const cmd = await prepareOrderCommand({
                            userScope,
                            businessId,
                            orderId: id,
                            operation: 'confirm_order',
                            expectedVersion: r.version,
                            body: confirmBody,
                          });
                          if (mountedCommandScope.current !== commandScope) return;
                          confirm.mutate(
                            { key: cmd.key, body: cmd.body },
                            {
                              onSuccess: () => {
                                void clearOrderCommand(userScope, businessId, id, 'confirm_order', cmd.key).catch(handleCommandStorageError);
                              },
                              onError: (err) => {
                                if (isTerminalClientError(err)) {
                                  void clearOrderCommand(userScope, businessId, id, 'confirm_order', cmd.key).catch(handleCommandStorageError);
                                }
                              },
                            },
                          );
                        })().catch(handleCommandStorageError);
                      }}
                    />
                  ) : null}
                </>
              )}
              {orderBundles.isError ? (
                <>
                  <Banner tone="bad">{lang === 'bn'
                    ? 'অনুমোদনের ইতিহাস লোড হয়নি। আবার চেষ্টা করুন।'
                    : 'Approval history could not be loaded. Retry before preparing or approving again.'}</Banner>
                  <Button variant="outline" label={t('retry')} onPress={() => void orderBundles.refetch()} />
                </>
              ) : null}
              {orderBundles.data && orderBundles.data.length > 0 ? (() => {
                const bundles = orderBundles.data;
                const latest = bundles[0];
                const earlier = bundles.slice(1);
                const latestUnavailable = isBundleUnavailableForApproval(latest, latest.id);
                const latestRecorded = latest.execution?.status === 'recorded';
                const latestApproved = !!latest.approval;
                const latestPillTone = latestRecorded ? 'good' : latestUnavailable ? 'warn' : latestApproved ? 'good' : 'neutral';
                const latestPillLabel = latestRecorded
                  ? t('sandboxRecorded')
                  : latestUnavailable
                    ? t('supersededBundle')
                    : latestApproved
                      ? t('bundleApproved')
                      : t('awaitingApprovalStatus');
                return (
                  <Card style={{ gap: 10 }}>
                    <View style={{ flexDirection: 'row', alignItems: 'center', justifyContent: 'space-between', gap: 8 }}>
                      <T style={{ fontFamily: fonts.textSemi, color: colors.ink }}>{t('preparedBundles')}</T>
                      <Pill tone={latestPillTone}>{latestPillLabel}</Pill>
                    </View>
                    <SummaryRow label={t('tabNew')} value={latest.option_key} />
                    <SummaryRow label={t('recipientEmail')} value={latest.recipient} />
                    <SummaryRow label="Subject" value={latest.subject} last={!latest.execution} />
                    {latest.execution ? (
                      <SummaryRow label="Recorded" value={latest.execution.receipt.recorded_at} last />
                    ) : null}
                    {latestRecorded ? (
                      <Button
                        label={t('viewSandboxReceipt')}
                        variant="outline"
                        onPress={() =>
                          router.push({
                            pathname: '/deals/[id]/approve',
                            params: { id, bundleId: latest.id },
                          })
                        }
                      />
                    ) : !latestUnavailable ? (
                      canApprove(role) ? (
                        <Button
                          label={latestApproved ? t('dispatchSandbox') : t('reviewAndApprove')}
                          trailingIcon="chevron"
                          onPress={() =>
                            router.push({
                              pathname: '/deals/[id]/approve',
                              params: { id, bundleId: latest.id },
                            })
                          }
                        />
                      ) : (
                        <Banner tone="soft">{t('awaitingApproverHandoff')}</Banner>
                      )
                    ) : null}
                    {earlier.length > 0 ? (
                      <View style={{ gap: 6, paddingTop: 4 }}>
                        <T style={{ color: colors.muted, fontSize: 12 }}>{t('previousBundles')}</T>
                        {earlier.map((item) => (
                          <View
                            key={item.id}
                            style={{ flexDirection: 'row', alignItems: 'center', justifyContent: 'space-between', gap: 8 }}
                          >
                            <T style={{ color: colors.muted, fontSize: 13, flex: 1 }}>
                              {item.option_key} · {item.recipient}
                            </T>
                            {item.execution?.status === 'recorded' ? (
                              <Button
                                label={t('viewSandboxReceipt')}
                                variant="outline"
                                onPress={() =>
                                  router.push({
                                    pathname: '/deals/[id]/approve',
                                    params: { id, bundleId: item.id },
                                  })
                                }
                              />
                            ) : (
                              <Pill tone="warn">{t('supersededBundle')}</Pill>
                            )}
                          </View>
                        ))}
                      </View>
                    ) : null}
                  </Card>
                );
              })() : null}
            </>
          );
        }}
      </QueryBoundary>
    </Screen>
  );
}
