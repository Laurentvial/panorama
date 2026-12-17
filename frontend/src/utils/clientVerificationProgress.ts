/**
 * Shared onboarding step completion checks for dashboard + verification flow.
 * Keep logic in one place so navigation and CTAs stay consistent.
 */

export type VerificationUser = Record<string, unknown> | null | undefined;

const hasValue = (user: VerificationUser, ...keys: string[]): boolean =>
  keys.some((key) => {
    const value = user?.[key];
    if (value === null || value === undefined) return false;
    if (typeof value === 'string') return value.trim().length > 0;
    return true;
  });

const hasArrayValues = (user: VerificationUser, ...keys: string[]): boolean =>
  keys.some((key) => {
    const value = user?.[key];
    return Array.isArray(value) && value.length > 0;
  });

export function isConfigStepCompletedForUser(
  user: VerificationUser,
  configStepNumber: number,
): boolean {
  if (!user) return false;

  switch (configStepNumber) {
    case 1:
      return (
        hasValue(user, 'firstName', 'fname') &&
        hasValue(user, 'lastName', 'lname') &&
        hasValue(user, 'sex') &&
        hasValue(user, 'birthDate', 'birth_date')
      );

    case 2:
      return (
        hasValue(user, 'address') &&
        hasValue(user, 'postalCode', 'postal_code') &&
        hasValue(user, 'city')
      );

    case 3:
      return (
        hasValue(user, 'primaryProfession', 'primary_profession') &&
        hasValue(user, 'annualNetIncome', 'annual_net_income') &&
        hasValue(user, 'totalLiquidities', 'total_liquidities')
      );

    case 4:
      return hasArrayValues(user, 'preferences');

    case 5:
      return (
        hasValue(user, 'tradingObjective', 'trading_objective') &&
        hasValue(user, 'plannedInvestment12m', 'planned_investment_12m')
      );

    case 6:
      return hasArrayValues(user, 'complianceFamilyFlags', 'compliance_family_flags');

    case 7:
      return hasArrayValues(user, 'fundsSources', 'funds_sources');

    case 8: {
      const kycStatus = (user.kycStatus ?? user.kyc_status ?? '').toString();
      return ['approved', 'submitted'].includes(kycStatus);
    }

    default:
      return false;
  }
}