import { useRouter } from 'expo-router';
import { useState } from 'react';

import { emptyOrderTerms, OrderTermsFields, orderTermsPayload, takaToMinor, validDate, withCostedSupplier } from '@/components/OrderTermsFields';
import { CurrencyPicker, RateInfo } from '@/components/CurrencyFields';
import { orderCosting, type PackagingEstimate } from '@/lib/order-costing';
import { Packaging } from '@/components/Packaging';
import { useRates } from '@/lib/use-rates';
import { normalizeEntry, type Currency, type Rates } from '@/lib/currency';
import { AddBuyer } from '@/components/AddBuyer';
import { CustomerPicker } from '@/components/CustomerPicker';
import { Banner, Button, Card, Field, Heading, Pill, ProgressBar, QueryBoundary, Screen, StickyBar, SummaryRow, T } from '@/components/ui';
import { fonts } from '@/constants/theme';
import { canWrite, useCreateOrder, useOverview, useRole } from '@/lib/api/hooks';
import type { MobileCustomerView } from '@/lib/api/orderfit';
import { ApiError, NetworkError } from '@/lib/api/client';
import { config } from '@/lib/config';
import { asciiDigits, formatMoney } from '@/lib/format';
import { usePrefs, type StringKey } from '@/lib/i18n';

type OrderDraft = { ref: string; orderValueTaka: string; paymentDays: string; costTaka: string; costDate: string; startDate: string; deliveryDate: string };

export default function NewOrder() {
  const { t, colors } = usePrefs();
  const router = useRouter();
  const role = useRole();
  const isMock = config.dataMode === 'mock';
  const ov = useOverview(isMock);
  const create = useCreateOrder();
  const [customer, setCustomer] = useState<MobileCustomerView>();
  const [step, setStep] = useState(1);
  const [addingBuyer, setAddingBuyer] = useState(false);
  const [attempted, setAttempted] = useState(false);
  const [terms, setTerms] = useState(emptyOrderTerms);
  const [d, setD] = useState<OrderDraft>({ ref: '', orderValueTaka: '', paymentDays: '', costTaka: '', costDate: '', startDate: '', deliveryDate: '' });
  const set = (k: keyof OrderDraft) => (v: string) => setD((p) => ({ ...p, [k]: v }));
  const setNumber = (k: keyof OrderDraft) => (v: string) => set(k)(asciiDigits(v));

  const reference = d.ref.trim();
  const [orderCurrency,setOrderCurrency] = useState<Currency>('BDT');
  const [costCurrency,setCostCurrency] = useState<Currency>('BDT');
  const [quantity,setQuantity] = useState('');
  const [packaging,setPackaging] = useState<PackagingEstimate | null>(null);
  const [fabric,setFabric] = useState('');
  const [reviewRates,setReviewRates] = useState<Rates>();
  const rates = useRates(orderCurrency !== 'BDT' || costCurrency !== 'BDT');
  const table = step === 3 ? reviewRates : rates.data;
  const revenue = normalizeEntry(d.orderValueTaka,orderCurrency,table);
  const supplier = normalizeEntry(d.costTaka,costCurrency,table);
  const orderMinor = revenue?.minor;
  const {costMinor, valid:costingValid, costing} = orderCosting(revenue,supplier,fabric,quantity,packaging);
  const paymentDays = Number(d.paymentDays);
  const validPaymentDays = /^\d{1,3}$/.test(d.paymentDays);
  const validOrderDate = validDate(d.startDate);
  const paymentDateOutOfRange = validOrderDate && validPaymentDays &&
    Date.parse(d.startDate) + paymentDays * 86_400_000 > Date.parse('9999-12-31');
  function detailIssue(): StringKey | undefined {
    if (!reference || /[\u0000-\u001f\u007f]/.test(reference)) return 'needOrderCode';
    if (!orderMinor) return 'needOrderValue';
    if (!validOrderDate) return 'needOrderDate';
    if (!validDate(d.deliveryDate) || d.deliveryDate < d.startDate) return 'needDeliveryDate';
    if (!customer) return 'needBuyer';
    // The API needs a date for any unpaid balance; ask here instead of showing its field name.
    const paidUpfront = terms.mode === 'bps' ? terms.advance === '10000'
      : !!terms.advance && takaToMinor(terms.advance) === orderMinor;
    if (!isMock && !paidUpfront && !terms.remainingDate) return 'needRemainingDate';
    if (!isMock) return;
    if (!validPaymentDays) return 'needPaymentDays';
    if (paymentDateOutOfRange) return 'paymentDateRange';
  }
  function supplierCostIssue(): StringKey | undefined {
    if (!d.costTaka && !d.costDate && !packaging) return;
    if (d.costTaka && !supplier) return 'needCostAmount';
    if (!costMinor) return 'needCostAmount';
    if (!validDate(d.costDate) || d.costDate < d.startDate) return 'needCostDate';
  }
  const detailsIssue = detailIssue();
  // Live orders: the apparel costing fields own the single 'supplier' line (amount in BDT,
  // after packaging and conversion); every other cost line comes from OrderTermsFields.
  const termsWithSupplier = withCostedSupplier(terms, 'supplier', d.costDate, d.costTaka, costMinor, !!packaging);
  const explicit = orderTermsPayload(termsWithSupplier, d.startDate);
  const zeroSupplier = !packaging && takaToMinor(d.costTaka) === '0';
  const costIssue = isMock ? supplierCostIssue()
    : d.costTaka && !supplier && !zeroSupplier ? 'needCostAmount'
    : explicit ? undefined : 'needCostDate';
  const issue = step === 1 ? detailsIssue : costIssue;
  const canSave = costingValid && !detailsIssue && !costIssue && canWrite(role) && (!isMock || !!ov.data);
  const goToStep = (next: number) => {
    setAttempted(false);
    if (next === 3) setReviewRates(rates.data);
    setStep(next);
  };

  const submit = () => {
    if (!canSave || create.isPending || !customer || !orderMinor || (!isMock && !explicit)) return;
    create.mutate(
      {
        body: {
          public_ref: reference,
          customer_id: customer.id,
          order_date: d.startDate,
          delivery_date: d.deliveryDate,
          order_value_minor: orderMinor,
          costing,
          ...(isMock ? {
            payment_days: paymentDays,
            supplier_cost: costMinor ? { amount_minor: costMinor, event_date: d.costDate } : null,
          } : explicit),
        },
        mockCash: isMock && ov.data
          ? { reserveMinor: ov.data.reserve_floor_minor, openingMinor: ov.data.kpis.total_balance_minor }
          : undefined,
      },
      { onSuccess: (id) => router.replace({ pathname: '/deals/[id]', params: { id } }) },
    );
  };

  if (!canWrite(role)) {
    return <Screen title={t('newOrderCheck')} back><Banner tone="warn">{t('noPermission')}</Banner></Screen>;
  }

  const bar = (
    <StickyBar>
      {attempted && issue ? <Banner tone="bad">{t(issue)}</Banner> : null}
      {step < 3 ? (
        <Button label={t(step === 1 ? 'enterCosts' : isMock ? 'reviewReserve' : 'next')} trailingIcon="chevron" disabled={(step === 1 && addingBuyer) || (step === 2 && !costingValid)} onPress={() => issue ? setAttempted(true) : goToStep(step + 1)} />
      ) : (
        <Button label={t('draftSave')} busy={create.isPending} disabled={!canSave} onPress={submit} />
      )}
    </StickyBar>
  );

  const saveErrorMessage = create.error instanceof ApiError
    ? (create.error.status === 409 ? t('draftConflict') : create.error.message)
    : create.error instanceof NetworkError
      ? t('errorNetwork')
      : t('errorGeneric');

  return (
    <Screen key={step} title={t('newOrderCheck')} back={step === 1 ? true : () => { if (!create.isPending) goToStep(step - 1); }} bar={bar} right={<Pill tone="neutral">{`${t('step')} ${step}/3`}</Pill>} belowHeader={<ProgressBar step={step} of={3} />}>
      {step === 1 ? (
        <>
          <Heading title={t('orderQ')} subtitle={t('orderQSub')} />
          <Field label={t('orderCode')} value={d.ref} onChangeText={set('ref')} autoCapitalize="characters" maxLength={64} />
          <Button label="Currency converter" variant="outline" onPress={()=>router.push('/more/currency')} />
          <CurrencyPicker label="Buyer currency" value={orderCurrency} onChange={setOrderCurrency} />
          <Field label={t('orderValue')} value={d.orderValueTaka} onChangeText={setNumber('orderValueTaka')} keyboardType="decimal-pad" suffix={orderCurrency} />
          {orderCurrency !== "BDT" && <RateInfo query={rates} from={orderCurrency} to="BDT" />}
          <Field label={t('dateOrder')} value={d.startDate} onChangeText={setNumber('startDate')} placeholder="YYYY-MM-DD" />
          <Field label={t('deliveryDate')} value={d.deliveryDate} onChangeText={setNumber('deliveryDate')} placeholder="YYYY-MM-DD" />
          <T style={{ fontFamily: fonts.textBold }}>{t('buyer')}: {customer?.name ?? t('noBuyer')}</T>
          <CustomerPicker selectedId={customer?.id} onSelect={setCustomer} />
          {canWrite(role) ? (
            <AddBuyer open={addingBuyer} setOpen={setAddingBuyer} onCreated={setCustomer} />
          ) : null}
          {isMock ? (
            <>
              <Field label={t('paymentDay')} value={d.paymentDays} onChangeText={setNumber('paymentDays')} keyboardType="number-pad" suffix={t('day')} />
              <T style={{ color: colors.muted, fontSize: 12 }}>{t('paymentAnchor')}</T>
              {paymentDateOutOfRange ? <Banner tone="warn">{t('paymentDateRange')}</Banner> : null}
            </>
          ) : <OrderTermsFields section="payments" value={terms} onChange={setTerms} />}
        </>
      ) : null}
      {step === 2 ? (
        <>
          <Heading title={t('costQ')} subtitle={t('costQSub')} />
          <Packaging order={reference} value={packaging} onApply={setPackaging} />
          <Button label="Currency converter" variant="outline" onPress={()=>router.push('/more/currency')} />
          <CurrencyPicker label="Supplier currency" value={costCurrency} onChange={setCostCurrency} />
          <Field label={packaging ? 'Supplier cost excluding packaging' : t('costAmount')} value={d.costTaka} onChangeText={setNumber('costTaka')} keyboardType="decimal-pad" suffix={costCurrency} />
          {costCurrency !== "BDT" && <RateInfo query={rates} from={costCurrency} to="BDT" />}
          <Field label="Fabric included in supplier cost (BDT, optional)" value={fabric} onChangeText={v=>setFabric(asciiDigits(v))} keyboardType="decimal-pad" />
          <Field label="Order quantity (pieces, optional)" value={quantity} onChangeText={v=>setQuantity(asciiDigits(v))} keyboardType="number-pad" />
          {!costingValid && <Banner tone="warn">Use a whole quantity up to 100 million and a positive fabric amount within the supplier total.</Banner>}
          <Field label={t('paymentDate')} value={d.costDate} onChangeText={setNumber('costDate')} placeholder="YYYY-MM-DD" />
          {isMock ? null : <OrderTermsFields section="costs" value={termsWithSupplier} onChange={setTerms} externalCostId="supplier" />}
        </>
      ) : null}
      {step === 3 ? (
        <>
          <Card><Heading title="Review amounts in BDT" /><T>{d.orderValueTaka} {orderCurrency} → {formatMoney(orderMinor ?? '0','BDT')}</T>
            {costMinor && <T>Supplier total · {formatMoney(costMinor,'BDT')}</T>}</Card>
          {isMock ? (
            <>
              <Heading title={t('reserveQ')} subtitle={t('reserveQSub')} />
              <QueryBoundary q={ov}>
                {(o) => (
                  <Card style={{ padding: 0, overflow: 'hidden' }}>
                    <SummaryRow label={t('openingCash')} value={formatMoney(o.kpis.total_balance_minor, o.primary_currency)} />
                    <SummaryRow label={t('minReserve')} value={formatMoney(o.reserve_floor_minor, o.primary_currency)} hi last />
                  </Card>
                )}
              </QueryBoundary>
              <Card tone="tip">
                <T style={{ fontFamily: fonts.textBold }}>{t('whyReserve')}</T>
                <T style={{ color: colors.muted }}>{t('whyReserveSub')}</T>
              </Card>
            </>
          ) : (
            <Banner tone="soft">{t('reserveResolvedSeparately')}</Banner>
          )}
          {create.isError ? <Banner tone="bad">{saveErrorMessage}</Banner> : null}
        </>
      ) : null}
    </Screen>
  );
}
