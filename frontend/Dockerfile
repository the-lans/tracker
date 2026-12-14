FROM node:26-slim AS build

WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci
COPY . .
# Раздел 19.1: Client ID Google встраивается в бандл при сборке — compose
# передаёт GOOGLE_OAUTH_CLIENT_ID из .env. Пустой аргумент не перекрывает
# frontend/.env локальной сборки.
ARG VITE_GOOGLE_CLIENT_ID=
RUN if [ -z "$VITE_GOOGLE_CLIENT_ID" ]; then unset VITE_GOOGLE_CLIENT_ID; fi; npm run build

FROM nginx:1.29-alpine

COPY --from=build /app/dist /usr/share/nginx/html
# Vite сохраняет права public-файлов: Nginx должен читать их независимо
# от umask и прав файлов в рабочем дереве сборки.
RUN chmod -R a+rX /usr/share/nginx/html
COPY nginx.conf /etc/nginx/conf.d/default.conf

EXPOSE 80
