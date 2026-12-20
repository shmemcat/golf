import { removeStorage } from "./storage";

const resultsKey = (userId: string) => `golf.results.v1:${encodeURIComponent(userId)}`;
export const clearResults = (userId: string) => removeStorage(resultsKey(userId));
