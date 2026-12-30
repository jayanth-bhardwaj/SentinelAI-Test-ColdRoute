FROM node:22-alpine AS build

WORKDIR /app
COPY package.json package-lock.json* ./
RUN if [ -f package-lock.json ]; then npm ci; else npm install; fi
COPY . .
RUN npm run build

FROM caddy:2.9-alpine
COPY --from=build /app/dist /srv/web
EXPOSE 8447
